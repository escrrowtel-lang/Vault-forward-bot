"""Telegram account sessions (Telethon MTProto), one session file per account."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from vault.config import Settings
from vault.db import Account, Database
from vault.logging_setup import account_logger

PHONE_RE = re.compile(r"^\+?\d{7,15}$")


class AccountError(RuntimeError):
    pass


@dataclass
class PendingLogin:
    """In-memory state for an interactive login in progress."""

    label: str
    phone: str
    client: TelegramClient
    phone_code_hash: str | None = None
    account_id: int | None = None
    reuse: bool = False  # True when re-logging into an existing account (no new slot used)
    extra: dict = field(default_factory=dict)


class AccountManager:
    """Owns one connected TelegramClient per authorized account."""

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self.clients: dict[int, TelegramClient] = {}
        self.accounts: dict[int, Account] = {}
        self.pending: dict[int, PendingLogin] = {}  # keyed by control-bot user id
        settings.sessions_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(settings.sessions_dir, 0o700)
        except OSError:
            pass

    def session_path(self, account_id: int) -> str:
        return str(self.settings.sessions_dir / f"account_{account_id}")

    def _client(self, session: str) -> TelegramClient:
        return TelegramClient(session, self.settings.api_id, self.settings.api_hash)

    async def load_all(self) -> None:
        """Connect every authorized account. Called on startup."""
        for account in await self.db.list_accounts():
            if not account.is_authorized:
                # Left behind by an interrupted login (restart or crash). Remove it so it
                # does not keep occupying one of the account slots.
                await self._discard_incomplete(account)
                continue
            self.accounts[account.id] = account
            try:
                client = self._client(account.session_file)
                await client.connect()
                if not await client.is_user_authorized():
                    account_logger(self.settings.log_dir, account.id).error(
                        "session no longer authorized; log in again"
                    )
                    await client.disconnect()
                    continue
                self.clients[account.id] = client
                account_logger(self.settings.log_dir, account.id).info("account connected")
            except Exception:  # noqa: BLE001 - one bad session must not stop the others
                logging.getLogger("vault.accounts").exception(
                    "failed to connect account %s", account.id
                )

    def get_client(self, account_id: int) -> TelegramClient:
        client = self.clients.get(account_id)
        if client is None:
            raise AccountError(f"Account {account_id} is not connected")
        return client

    async def shutdown(self) -> None:
        for client in self.clients.values():
            await client.disconnect()
        self.clients.clear()

    # ---------- interactive login ----------

    async def begin_login(self, user_id: int, label: str, phone: str,
                          reuse_account_id: int | None = None) -> None:
        """Start a login. With reuse_account_id, log an existing account in again:
        it keeps its id and slot, so the account limit is not checked."""
        if not PHONE_RE.match(phone.replace(" ", "")):
            raise AccountError("Phone must be in international format, e.g. +919812345678")
        phone = phone.replace(" ", "")

        if reuse_account_id is None:
            existing = await self.db.count_accounts()
            if existing >= self.settings.max_accounts:
                raise AccountError(f"Account limit reached ({self.settings.max_accounts})")
            if any(a.phone == phone for a in self.accounts.values()):
                raise AccountError("That phone number is already registered")
            # Session file path needs an id, so reserve the row first.
            account = await self.db.create_account(label, phone, session_file="")
            session_file = self.session_path(account.id)
            await self.db.pool.execute(
                "UPDATE accounts SET session_file = $2 WHERE id = $1", account.id, session_file
            )
            account.session_file = session_file
            self.accounts[account.id] = account
        else:
            account = await self.db.get_account(reuse_account_id)
            if account is None:
                raise AccountError("That account no longer exists.")
            if account.phone != phone:
                raise AccountError(f"Use this account's own phone number: {account.phone}")
            # Drop the expired session so the new login writes a fresh one.
            await self._drop_session(account.id)
            account.session_file = self.session_path(account.id)
            self.accounts[account.id] = account

        client = self._client(self.session_path(account.id))
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
        except Exception:
            await client.disconnect()
            if reuse_account_id is None:
                await self._discard_incomplete(account)
            raise
        self.pending[user_id] = PendingLogin(
            label=label, phone=phone, client=client,
            phone_code_hash=sent.phone_code_hash, account_id=account.id,
            reuse=reuse_account_id is not None,
        )

    async def _drop_session(self, account_id: int) -> None:
        """Disconnect an account's client and delete its session files."""
        old = self.clients.pop(account_id, None)
        if old is not None:
            await old.disconnect()
        base = self.session_path(account_id)
        for suffix in (".session", ".session-journal"):
            path = Path(base + suffix)
            if path.exists():
                path.unlink()

    async def submit_code(self, user_id: int, code: str) -> str:
        """Returns 'ok' when signed in, or 'password' when 2FA is required."""
        login = self._pending(user_id)
        code = code.strip().replace(" ", "")
        try:
            await login.client.sign_in(
                phone=login.phone, code=code, phone_code_hash=login.phone_code_hash
            )
        except SessionPasswordNeededError:
            return "password"
        await self._finish_login(user_id)
        return "ok"

    async def submit_password(self, user_id: int, password: str) -> None:
        login = self._pending(user_id)
        await login.client.sign_in(password=password)
        await self._finish_login(user_id)

    async def cancel_login(self, user_id: int) -> None:
        login = self.pending.pop(user_id, None)
        if login is None:
            return
        await login.client.disconnect()
        if login.reuse and login.account_id is not None:
            # Keep the account row. Its old session was already removed, so it shows as
            # "not connected" until a re-login succeeds.
            session = Path(login.client.session.filename)
            if session.exists():
                session.unlink()
            return
        if login.account_id is not None:
            # Remove the half-created account so the 4-account limit is not wasted.
            await self.db.delete_account(login.account_id)
            self.accounts.pop(login.account_id, None)
            session = Path(login.client.session.filename)
            if session.exists():
                session.unlink()

    async def _discard_incomplete(self, account: Account) -> None:
        """Delete a login row that never finished, plus its session files."""
        await self.db.delete_account(account.id)
        self.accounts.pop(account.id, None)
        base = self.session_path(account.id)
        for suffix in (".session", ".session-journal"):
            path = Path(base + suffix)
            if path.exists():
                path.unlink()
        logging.getLogger("vault.accounts").info(
            "discarded unfinished login for account %s", account.id)

    def _pending(self, user_id: int) -> PendingLogin:
        login = self.pending.get(user_id)
        if login is None:
            raise AccountError("No login in progress")
        return login

    async def _finish_login(self, user_id: int) -> None:
        login = self.pending.pop(user_id)
        me = await login.client.get_me()
        await self.db.mark_account_authorized(login.account_id, me.id)
        try:
            os.chmod(login.client.session.filename, 0o600)
        except OSError:
            pass
        self.clients[login.account_id] = login.client
        account = self.accounts[login.account_id]
        account.is_authorized = True
        account.telegram_user_id = me.id
        account_logger(self.settings.log_dir, login.account_id).info(
            "account authorized as telegram user %s", me.id
        )
