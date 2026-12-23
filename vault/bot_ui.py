"""Button-driven Telegram control panel.

Only ADMIN_USER_IDS may use it. All long-running work happens in the task
engine; the panel only starts, observes, and controls tasks.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from telethon import Button, TelegramClient, events
from telethon.errors import MessageNotModifiedError, RPCError

from vault.accounts import AccountError, AccountManager
from vault.config import Settings
from vault.db import Database, Task
from vault.removal import RemovalError, remove_account
from vault.tasks import Analysis, ChatRef, TaskError, TaskManager, TaskRunner, analyze_source, resolve_chat

log = logging.getLogger("vault.bot")

MENU = [
    [Button.inline("Accounts", b"a:acc_list"), Button.inline("Add Account", b"a:acc_add")],
    [Button.inline("Select Account", b"a:acc_pick"), Button.inline("New Task", b"a:task_new")],
    [Button.inline("Active Tasks", b"a:tasks_active"), Button.inline("Task History", b"a:history")],
    [Button.inline("Statistics", b"a:stats"), Button.inline("Forwarding Settings", b"a:settings")],
    [Button.inline("Admins", b"a:admins"), Button.inline("Remove Account", b"a:acc_remove")],
]
BACK = [Button.inline("Back to menu", b"a:menu")]


@dataclass
class Draft:
    """A task being configured by one operator."""

    account_id: int
    source: ChatRef | None = None
    destination: ChatRef | None = None
    analysis: Analysis | None = None


class ControlBot:
    def __init__(self, settings: Settings, db: Database, accounts: AccountManager):
        self.settings = settings
        self.db = db
        self.accounts = accounts
        self.tasks: TaskManager | None = None  # assigned by main() after construction
        self.client: TelegramClient | None = None
        self.selected: dict[int, int] = {}  # operator id -> account id
        self.drafts: dict[int, Draft] = {}
        self.awaiting: dict[int, str] = {}  # operator id -> expected text input
        self.pending_labels: dict[int, str] = {}  # operator id -> label during Add Account
        self.status_msgs: dict[int, tuple[int, int]] = {}  # task id -> (chat, message)
        self.extra_admins: set[int] = set()  # added at runtime with /addadmin

    # ---------- startup ----------

    async def start(self) -> None:
        self.client = TelegramClient(
            str(self.settings.sessions_dir / "control_bot"),
            self.settings.api_id, self.settings.api_hash,
        )
        await self.client.start(bot_token=self.settings.bot_token)
        self.client.add_event_handler(self._on_command, events.NewMessage(incoming=True, func=lambda e: e.raw_text and e.raw_text.startswith("/")))
        self.client.add_event_handler(self._on_text, events.NewMessage(incoming=True, func=lambda e: e.raw_text and not e.raw_text.startswith("/")))
        self.client.add_event_handler(self._on_button, events.CallbackQuery())
        self.extra_admins = set(await self.db.list_bot_admins())
        log.info("control panel online (%d extra admin(s))", len(self.extra_admins))

    async def stop(self) -> None:
        if self.client:
            await self.client.disconnect()

    def _allowed(self, user_id: int) -> bool:
        return user_id in self.settings.admin_user_ids or user_id in self.extra_admins

    def _is_owner(self, user_id: int) -> bool:
        # Owners come from ADMIN_USER_IDS in .env. Only owners manage other admins.
        return user_id in self.settings.admin_user_ids

    # ---------- progress (called by the task engine) ----------

    async def on_progress(self, runner: TaskRunner) -> None:
        target = self.status_msgs.get(runner.task.id)
        if target is None and runner.task.status_chat_id and runner.task.status_message_id:
            target = (runner.task.status_chat_id, runner.task.status_message_id)
        if target is None or self.client is None:
            return
        snap = runner.snapshot()
        finished = runner.finished
        try:
            await self.client.edit_message(
                target[0], target[1], render_progress(snap, runner),
                buttons=None if finished else task_controls(runner.task.id, runner.status),
                parse_mode=None,
            )
        except MessageNotModifiedError:
            pass
        except RPCError as exc:
            log.warning("could not edit status message for task %s: %s", runner.task.id, exc)
        if finished:
            self.status_msgs.pop(runner.task.id, None)

    # ---------- routing ----------

    async def _on_command(self, event) -> None:
        if not self._allowed(event.sender_id):
            await event.respond("Not authorized.")
            return
        command = event.raw_text.split()[0].lower().split("@")[0]
        if command in ("/start", "/menu"):
            self.awaiting.pop(event.sender_id, None)
            await self._show(event, MENU_TEXT, MENU)
        elif command == "/cancel":
            await self._cancel_flow(event.sender_id)
            await self._show(event, "Cancelled.", MENU)
        elif command in ("/addadmin", "/removeadmin", "/admins"):
            await self._admin_command(event, command)
        elif command == "/removeaccount":
            await self._remove_account_command(event)
        else:
            await self._show(event, "Unknown command. Use /menu.", MENU)

    async def _on_text(self, event) -> None:
        uid = event.sender_id
        if not self._allowed(uid):
            return
        step = self.awaiting.get(uid)
        if step is None:
            return
        text = event.raw_text.strip()
        self.awaiting.pop(uid, None)
        try:
            await self._handle_text(event, step, text)
        except (AccountError, TaskError) as exc:
            # Keep login steps open so a typo (wrong code, password) can be retried.
            if step in ("acc_code", "acc_password") and uid in self.accounts.pending:
                self.awaiting[uid] = step
                await self._show(event, f"Error: {exc}. Try again, or /cancel.", None)
            else:
                await self._show(event, f"Error: {exc}", MENU)
        except Exception as exc:  # noqa: BLE001 - keep the panel alive
            log.exception("text handler failed")
            if step in ("acc_code", "acc_password") and uid in self.accounts.pending:
                self.awaiting[uid] = step
                await self._show(event, f"Telegram rejected that ({type(exc).__name__}). "
                                        "Send it again, or /cancel.", None)
            else:
                await self._show(event, f"Unexpected error: {exc}", MENU)

    async def _on_button(self, event) -> None:
        if not self._allowed(event.sender_id):
            await event.answer("Not authorized", alert=True)
            return
        data = event.data.decode("utf-8")
        parts = data.split(":")
        name = parts[1] if len(parts) >= 2 and parts[0] == "a" else ""
        arg = ":".join(parts[2:])
        try:
            handler = getattr(self, f"_act_{name}", None) if name else None
            if handler is None:
                await event.answer("Unknown action")
                return
            await handler(event, arg)
        except (AccountError, TaskError) as exc:
            await event.answer(str(exc), alert=True)
        except Exception as exc:  # noqa: BLE001
            log.exception("button handler failed")
            await event.answer(f"Error: {exc}"[:180], alert=True)

    # ---------- shared admin and removal logic (commands and buttons both use these) ----------

    async def _set_admin(self, sender: int, target: int, add: bool) -> str:
        if not self._is_owner(sender):
            return "Only the owner can manage admins."
        if target in self.settings.admin_user_ids:
            return "That ID is an owner (set in .env), so it cannot be changed here."
        if add:
            await self.db.add_bot_admin(target, sender)
            self.extra_admins.add(target)
            return f"Added admin {target}."
        removed = await self.db.remove_bot_admin(target)
        self.extra_admins.discard(target)
        return f"Removed admin {target}." if removed else "That ID was not an added admin."

    async def _remove_account(self, account_id: int) -> str:
        if self.tasks and any(r.task.account_id == account_id for r in self.tasks.active()):
            return "That account has a running or paused task. Stop it first."
        message = await remove_account(self.settings, self.db, account_id)
        client = self.accounts.clients.pop(account_id, None)
        if client is not None:
            await client.disconnect()
        self.accounts.accounts.pop(account_id, None)
        return message

    # ---------- admin management (owners only) ----------

    async def _admin_command(self, event, command: str) -> None:
        if not self._is_owner(event.sender_id):
            await event.respond("Only the owner can manage admins.")
            return
        args = event.raw_text.split()[1:]
        if command == "/admins":
            extras = sorted(self.extra_admins)
            owners = sorted(self.settings.admin_user_ids)
            text = ("Owners (from .env): " + ", ".join(map(str, owners)) +
                    "\nAdded admins: " + (", ".join(map(str, extras)) or "none"))
            await event.respond(text, parse_mode=None)
            return
        if len(args) != 1 or not args[0].isdigit():
            await event.respond(f"Usage: {command} <numeric Telegram user ID>", parse_mode=None)
            return
        target = int(args[0])
        if command == "/addadmin":
            if target in self.settings.admin_user_ids:
                await event.respond("That ID is already an owner.", parse_mode=None)
                return
            await event.respond(await self._set_admin(event.sender_id, target, add=True), parse_mode=None)
        else:  # /removeadmin
            if target in self.settings.admin_user_ids:
                await event.respond("Owners cannot be removed here. Edit ADMIN_USER_IDS in .env.",
                                    parse_mode=None)
                return
            await event.respond(await self._set_admin(event.sender_id, target, add=False), parse_mode=None)

    async def _remove_account_command(self, event) -> None:
        # Usage: /removeaccount <id> yes   (the word "yes" is required, since task history is deleted)
        args = event.raw_text.split()[1:]
        if len(args) != 2 or not args[0].isdigit() or args[1].lower() != "yes":
            await event.respond("Usage: /removeaccount <account id> yes\n"
                                "This deletes the account and its task history. Check ids with /menu > Accounts.",
                                parse_mode=None)
            return
        account_id = int(args[0])
        try:
            message = await self._remove_account(account_id)
        except RemovalError as exc:
            message = f"Not removed: {exc}"
        await event.respond(message, parse_mode=None)

    # ---------- helpers ----------

    async def _show(self, event, text: str, buttons: Any = None) -> None:
        if isinstance(event, events.CallbackQuery.Event):
            try:
                await event.edit(text, buttons=buttons, parse_mode=None)
            except MessageNotModifiedError:
                pass
        else:
            await event.respond(text, buttons=buttons, parse_mode=None)

    def _label(self, account_id: int) -> str:
        account = self.accounts.accounts.get(account_id)
        return account.label if account else f"account {account_id}"

    def _selected_account(self, uid: int) -> int:
        account_id = self.selected.get(uid)
        if account_id is None:
            raise AccountError("Select an account first (Select Account).")
        return account_id

    async def _cancel_flow(self, uid: int) -> None:
        self.awaiting.pop(uid, None)
        self.pending_labels.pop(uid, None)
        self.drafts.pop(uid, None)
        await self.accounts.cancel_login(uid)

    # ---------- account actions ----------

    async def _act_menu(self, event, arg: str) -> None:
        self.awaiting.pop(event.sender_id, None)
        await self._show(event, MENU_TEXT, MENU)

    async def _act_acc_list(self, event, arg: str) -> None:
        accounts = await self.db.list_accounts()
        if not accounts:
            await self._show(event, "No accounts yet. Use Add Account.", MENU)
            return
        lines = []
        for a in accounts:
            status = "connected" if a.id in self.accounts.clients else (
                "authorized, not connected" if a.is_authorized else "login incomplete")
            marker = " (selected)" if self.selected.get(event.sender_id) == a.id else ""
            lines.append(f"#{a.id} {a.label} {a.phone} - {status}{marker}")
        await self._show(event, "Accounts (max %d):\n%s" % (
            self.settings.max_accounts, "\n".join(lines)), BACK)

    async def _act_acc_pick(self, event, arg: str) -> None:
        if arg:
            account_id = int(arg)
            if account_id not in self.accounts.clients:
                raise AccountError("That account is not connected.")
            self.selected[event.sender_id] = account_id
            self.drafts.pop(event.sender_id, None)
            await self._show(event, f"Selected account: {self._label(account_id)}", MENU)
            return
        connected = [a for a in await self.db.list_accounts() if a.id in self.accounts.clients]
        if not connected:
            raise AccountError("No connected accounts. Add one first.")
        buttons = [[Button.inline(f"{a.label} ({a.phone})", f"a:acc_pick:{a.id}".encode())]
                   for a in connected] + [BACK]
        await self._show(event, "Choose the account for the next task:", buttons)

    async def _act_acc_add(self, event, arg: str) -> None:
        if await self.db.count_accounts() >= self.settings.max_accounts:
            raise AccountError(f"Account limit reached ({self.settings.max_accounts}).")
        self.awaiting[event.sender_id] = "acc_label"
        await self._show(event, "Add account. Send a short label for this account (e.g. 'main').\n"
                                "Send /cancel to stop.", None)

    async def _act_admins(self, event, arg: str) -> None:
        if not self._is_owner(event.sender_id):
            await self._show(event, "Only the owner can manage admins.", MENU)
            return
        owners = ", ".join(map(str, sorted(self.settings.admin_user_ids)))
        extras = ", ".join(map(str, sorted(self.extra_admins))) or "none"
        await self._show(event, f"Owners (from .env): {owners}\nAdded admins: {extras}", [
            [Button.inline("Add admin", b"a:admin_add"), Button.inline("Remove admin", b"a:admin_rm")],
            BACK,
        ])

    async def _act_admin_add(self, event, arg: str) -> None:
        if not self._is_owner(event.sender_id):
            raise AccountError("Only the owner can manage admins.")
        self.awaiting[event.sender_id] = "admin_add"
        await self._show(event, "Send the numeric Telegram user ID to add as admin.", None)

    async def _act_admin_rm(self, event, arg: str) -> None:
        if not self._is_owner(event.sender_id):
            raise AccountError("Only the owner can manage admins.")
        self.awaiting[event.sender_id] = "admin_remove"
        await self._show(event, "Send the numeric Telegram user ID to remove from admins.", None)

    async def _act_acc_remove(self, event, arg: str) -> None:
        accounts = await self.db.list_accounts()
        if not accounts:
            await self._show(event, "No accounts to remove.", MENU)
            return
        buttons = [[Button.inline(f"Remove #{a.id} {a.label}", f"a:acc_rm:{a.id}".encode())]
                   for a in accounts] + [BACK]
        await self._show(event, "Choose an account to remove. This also deletes its task history.", buttons)

    async def _act_acc_rm(self, event, arg: str) -> None:
        account_id = int(arg)
        account = await self.db.get_account(account_id)
        if account is None:
            raise AccountError("That account no longer exists.")
        await self._show(event, f"Remove account #{account_id} ({account.label})? "
                                "This deletes its session and task history.", [
            [Button.inline("Yes, remove it", f"a:acc_rmyes:{account_id}".encode()),
             Button.inline("No", b"a:acc_remove")],
        ])

    async def _act_acc_rmyes(self, event, arg: str) -> None:
        try:
            message = await self._remove_account(int(arg))
        except RemovalError as exc:
            message = f"Not removed: {exc}"
        await self._show(event, message, MENU)

    async def _act_login_cancel(self, event, arg: str) -> None:
        await self._cancel_flow(event.sender_id)
        await self._show(event, "Login cancelled.", MENU)

    # ---------- task setup actions ----------

    async def _act_task_new(self, event, arg: str) -> None:
        account_id = self._selected_account(event.sender_id)
        if account_id not in self.accounts.clients:
            raise AccountError("The selected account is not connected.")
        self.drafts[event.sender_id] = Draft(account_id=account_id)
        await self._show(event, f"New Original Forward task using {self._label(account_id)}.\n\n"
                                "Next, add the source, then the destination.",
                         [[Button.inline("Add Source", b"a:task_src")],
                          [Button.inline("Add Destination", b"a:task_dst")], BACK])

    async def _act_task_src(self, event, arg: str) -> None:
        self._draft(event.sender_id)
        self.awaiting[event.sender_id] = "task_src"
        await self._show(event, "Send the SOURCE public group/channel: @username, t.me link, or numeric ID.", None)

    async def _act_task_dst(self, event, arg: str) -> None:
        self._draft(event.sender_id)
        self.awaiting[event.sender_id] = "task_dst"
        await self._show(event, "Send the DESTINATION group/channel: @username, t.me link, or numeric ID.", None)

    async def _act_task_analyze(self, event, arg: str) -> None:
        draft = self._draft(event.sender_id)
        if draft.source is None or draft.destination is None:
            raise TaskError("Set both source and destination first.")
        await event.answer("Analyzing...")
        await self._show(event, "Analyzing source history. Large channels can take several minutes...", None)
        client = self.accounts.get_client(draft.account_id)
        draft.analysis = await analyze_source(client, draft.source)
        await self._show(event, render_analysis(draft), [
            [Button.inline("Start Processing", b"a:task_start")],
            [Button.inline("Cancel", b"a:task_cancel")],
        ])

    async def _act_task_start(self, event, arg: str) -> None:
        uid = event.sender_id
        draft = self._draft(uid)
        if draft.analysis is None or draft.source is None or draft.destination is None:
            raise TaskError("Analyze the source before starting.")
        if draft.analysis.forward_restricted:
            raise TaskError("Telegram reports forwarding is restricted for this source. "
                            "Nothing can be forwarded from it.")
        if draft.analysis.total_eligible == 0:
            raise TaskError("No forwardable messages were found in this source.")
        if self.tasks is None:
            raise TaskError("Task engine is not ready.")

        status = await self.client.send_message(uid, "Starting task...", parse_mode=None)
        runner = await self.tasks.start_task(
            draft.account_id, draft.source, draft.destination, draft.analysis,
            status_chat_id=uid, status_message_id=status.id,
        )
        self.status_msgs[runner.task.id] = (uid, status.id)
        self.drafts.pop(uid, None)
        await event.answer(f"Task #{runner.task.id} started")
        await self._show(event, f"Task #{runner.task.id} started. Live progress is in the status message below.",
                         MENU)

    async def _act_task_cancel(self, event, arg: str) -> None:
        self.drafts.pop(event.sender_id, None)
        await self._show(event, "Task setup cancelled.", MENU)

    # ---------- monitoring actions ----------

    async def _act_tasks_active(self, event, arg: str) -> None:
        active = self.tasks.active() if self.tasks else []
        if not active:
            await self._show(event, "No active tasks.", MENU)
            return
        lines, buttons = [], []
        for r in active:
            lines.append(f"#{r.task.id} [{r.status}] {r.task.source_title} -> {r.task.destination_title} "
                         f"({r.snapshot()['percent']:.0f}%)")
            buttons.extend(task_controls(r.task.id, r.status))
        await self._show(event, "Active tasks:\n" + "\n".join(lines), buttons + [BACK])

    async def _act_task_pause(self, event, arg: str) -> None:
        runner = self._runner(arg)
        await runner.pause()
        await event.answer("Paused")

    async def _act_task_resume(self, event, arg: str) -> None:
        runner = self._runner(arg)
        await runner.resume()
        await event.answer("Resumed")

    async def _act_task_stop(self, event, arg: str) -> None:
        runner = self._runner(arg)
        await runner.stop()
        await event.answer("Stopping...")

    async def _act_history(self, event, arg: str) -> None:
        tasks = await self.db.list_tasks(limit=10)
        if not tasks:
            await self._show(event, "No task history yet.", BACK)
            return
        await self._show(event, "Recent tasks:\n" + "\n".join(render_history_line(t, self._label(t.account_id))
                                                                for t in tasks), BACK)

    async def _act_stats(self, event, arg: str) -> None:
        accounts = await self.db.list_accounts()
        if not accounts:
            await self._show(event, "No accounts yet.", BACK)
            return
        lines = []
        for a in accounts:
            s = await self.db.account_stats(a.id)
            lines.append(f"{a.label}: tasks={s['tasks']} completed={s['completed']} running={s['running']} "
                         f"sent={s['sent']} failed={s['failed']} skipped={s['skipped']}")
        await self._show(event, "Statistics:\n" + "\n".join(lines), BACK)

    async def _act_settings(self, event, arg: str) -> None:
        await self._show(event, (
            "Forwarding settings\n"
            "Mode: Original Forward (native Telegram forwarding)\n"
            f"Batch size: {self.settings.batch_size} IDs per call\n"
            f"Delay between batches: {self.settings.delay_between_batches}s\n"
            f"Progress update every: {self.settings.progress_update_interval}s\n"
            "Captions, sender and source attribution are preserved by Telegram."
        ), BACK)

    # ---------- text input steps ----------

    async def _handle_text(self, event, step: str, text: str) -> None:
        uid = event.sender_id
        if step == "acc_label":
            if not text or len(text) > 40:
                raise AccountError("Label must be 1-40 characters.")
            self.pending_labels[uid] = text
            self.awaiting[uid] = "acc_phone"
            await self._show(event, "Send the phone number in international format, e.g. +919812345678.", None)
        elif step == "acc_phone":
            label = self.pending_labels.pop(uid, "account")
            await self.accounts.begin_login(uid, label, text)
            self.awaiting[uid] = "acc_code"
            await self._show(event, "Telegram sent a login code to that account. Send the code here.", None)
        elif step == "acc_code":
            result = await self.accounts.submit_code(uid, text)
            if result == "password":
                self.awaiting[uid] = "acc_password"
                await self._show(event, "This account has two-step verification. Send its password.", None)
            else:
                await self._show(event, "Account connected and ready.", MENU)
        elif step == "acc_password":
            await self.accounts.submit_password(uid, text)
            await self._show(event, "Account connected and ready.", MENU)
        elif step in ("admin_add", "admin_remove"):
            if not text.isdigit():
                raise AccountError("Send a numeric Telegram user ID.")
            message = await self._set_admin(uid, int(text), add=(step == "admin_add"))
            await self._show(event, message, MENU)
        elif step in ("task_src", "task_dst"):
            draft = self._draft(uid)
            client = self.accounts.get_client(draft.account_id)
            chat = await resolve_chat(client, text)
            if step == "task_src":
                draft.source = chat
                draft.analysis = None
                msg = f"Source set: {chat.title} ({chat.chat_id})"
            else:
                draft.destination = chat
                draft.analysis = None
                msg = f"Destination set: {chat.title} ({chat.chat_id})"
            await self._show(event, msg, [
                [Button.inline("Add Source", b"a:task_src"), Button.inline("Add Destination", b"a:task_dst")],
                [Button.inline("Analyze", b"a:task_analyze")],
                BACK,
            ])
        else:
            await self._show(event, "Nothing to do here. Use /menu.", MENU)

    def _draft(self, uid: int) -> Draft:
        draft = self.drafts.get(uid)
        if draft is None:
            raise TaskError("Start with New Task.")
        return draft

    def _runner(self, arg: str) -> TaskRunner:
        if self.tasks is None or not arg.isdigit():
            raise TaskError("Unknown task.")
        runner = self.tasks.get(int(arg))
        if runner is None or runner.finished:
            raise TaskError("That task is not active.")
        return runner


MENU_TEXT = "Vault Forward Bot - control panel (updated: Admins and Remove Account buttons added). Choose an action:"


def task_controls(task_id: int, status: str) -> list:
    row = []
    if status == "running":
        row.append(Button.inline("Pause", f"a:task_pause:{task_id}".encode()))
    elif status == "paused":
        row.append(Button.inline("Resume", f"a:task_resume:{task_id}".encode()))
    row.append(Button.inline("Stop", f"a:task_stop:{task_id}".encode()))
    return [row]


def render_progress(snap: dict[str, Any], runner: TaskRunner) -> str:
    lines = [
        f"Task #{snap['task_id']} - {snap['status'].upper()}",
        f"Account: {snap['account']}",
        f"Source: {snap['source']}",
        f"Destination: {snap['destination']}",
        "Mode: Original Forward",
        "",
        f"Analyzed messages: {snap['analyzed']}",
        f"Eligible messages: {snap['eligible']}",
        f"Sent: {snap['sent']}",
        f"Remaining: {snap['remaining']}",
        f"Failed: {snap['failed']}",
        f"Skipped: {snap['skipped']}",
        f"Progress: {snap['percent']:.1f}%",
    ]
    if snap["last_error"]:
        lines.append(f"Last note: {snap['last_error']}")
    return "\n".join(lines)


def render_analysis(draft: Draft) -> str:
    a = draft.analysis
    lines = [
        "Analysis complete",
        f"Source: {draft.source.title}",
        f"Destination: {draft.destination.title}",
        "",
        f"Total messages: {a.total_analyzed}",
        f"Forwardable messages: {a.total_eligible}",
        f"Media messages: {a.media_messages}",
        f"Text-only messages: {a.text_only_messages}",
        f"Service messages (not forwarded): {a.service_messages}",
    ]
    if a.forward_restricted:
        lines.append("Warning: forwarding is restricted for this source; Start is disabled.")
    return "\n".join(lines)


def render_history_line(task: Task, label: str) -> str:
    return (f"#{task.id} [{task.status}] {label}: {task.source_title} -> {task.destination_title} "
            f"sent={task.sent_count} failed={task.failed_count} skipped={task.skipped_count}")
