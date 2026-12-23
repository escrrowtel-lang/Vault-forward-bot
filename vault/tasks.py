"""Original Forward task engine.

Each task belongs to exactly one account and runs its own asyncio loop, so
tasks on different accounts run simultaneously.

Messages are sent as clean copies (no "Forwarded from" header). Captions /
descriptions on photos, videos and other media are preserved. Restricted
sources are still skipped and reported, never bypassed.

Delivery guarantees:
- A message is recorded in processed_items before it is sent and updated after.
- Messages already recorded for a task are never sent again.
- Rows left 'pending' by a crash are flagged 'needs_review', not re-sent.
- A user Stop never advances the cursor past unprocessed messages.
- Process shutdown leaves tasks 'running' so they resume on the next start.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatForwardsRestrictedError,
    ChatWriteForbiddenError,
    FloodWaitError,
    RPCError,
    SlowModeWaitError,
    UserBannedInChannelError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.custom.message import Message

from vault.batching import chunk_ids, drop_already_done
from vault.config import Settings
from vault.db import Database, Task
from vault.logging_setup import task_logger
from vault.policy import SKIP_RESTRICTED, Decision, MessageFacts, classify_message

log = logging.getLogger("vault.tasks")

ProgressCallback = Callable[["TaskRunner"], Awaitable[None]]

ACCESS_ERRORS = (
    ChannelPrivateError,
    ChannelInvalidError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserBannedInChannelError,
)
TERMINAL_STATES = ("completed", "failed", "stopped")


def is_transport_error(exc: BaseException) -> bool:
    """True for network failures. Telethon raises ValueError('Request was unsuccessful\n    N time(s)') when a request cannot get through after its internal retries, so that\n    message is matched explicitly."""
    if isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError)):
        return True
    return isinstance(exc, ValueError) and "Request was unsuccessful" in str(exc)


class TaskError(RuntimeError):
    """A user-facing error (bad link, no access, etc.)."""


class StopRequested(Exception):
    """Raised internally when a user Stop interrupts a retry wait."""


@dataclass
class ChatRef:
    entity: Any
    chat_id: int
    title: str


@dataclass
class Analysis:
    total_analyzed: int
    total_eligible: int
    service_messages: int
    text_only_messages: int
    media_messages: int
    forward_restricted: bool


async def resolve_chat(client: TelegramClient, ref: str) -> ChatRef:
    """Resolve a public @username, t.me link, or numeric ID into a chat."""
    raw = ref.strip()
    if not raw:
        raise TaskError("Empty chat reference")
    if re.fullmatch(r"-?\\d+", raw):
        # Numeric IDs of private chats are only found through the account's own dialogs.
        # Telethon's get_entity() cannot resolve them from a bare ID on a fresh session.
        wanted = int(raw)
        entity = None
        async for dialog in client.iter_dialogs():
            if dialog.id == wanted:
                entity = dialog.entity
                break
        if entity is None:
            raise TaskError(
                f"{raw} is not in this account's chat list. Join that group/channel "
                "with this account first, then send the ID again."
            )
    else:
        try:
            entity = await client.get_entity(raw)
        except (ValueError, UsernameInvalidError, UsernameNotOccupiedError) as exc:
            raise TaskError(f"Could not find a public chat for {raw!r}") from exc
        except ACCESS_ERRORS as exc:
            raise TaskError(f"This account has no access to {raw!r}") from exc
    title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or str(raw)
    return ChatRef(entity=entity, chat_id=utils.get_peer_id(entity), title=title)


def _facts(msg: Message) -> MessageFacts:
    return MessageFacts(
        message_id=msg.id,
        is_service=getattr(msg, "action", None) is not None,
        is_empty=False,
        has_content=bool(msg.text or msg.media or msg.action),
    )


async def analyze_source(client: TelegramClient, source: ChatRef) -> Analysis:
    """Count every historical message in the source and how many are forwardable."""
    restricted = bool(getattr(source.entity, "noforwards", False))
    analyzed = eligible = service = text_only = media = 0
    async for msg in client.iter_messages(source.entity, reverse=True):
        analyzed += 1
        facts = _facts(msg)
        if facts.is_service:
            service += 1
        elif msg.media:
            media += 1
        elif msg.text:
            text_only += 1
        verdict = classify_message(facts, source_forward_restricted=restricted)
        if verdict.decision is Decision.FORWARD:
            eligible += 1
    return Analysis(
        total_analyzed=analyzed,
        total_eligible=eligible,
        service_messages=service,
        text_only_messages=text_only,
        media_messages=media,
        forward_restricted=restricted,
    )


@dataclass
class Counters:
    sent: int = 0
    failed: int = 0
    skipped: int = 0


@dataclass
class TaskRunner:
    settings: Settings
    db: Database
    client: TelegramClient
    task: Task
    account_label: str
    on_update: ProgressCallback | None = None
    counters: Counters = field(default_factory=Counters)
    status: str = "running"
    last_error: str | None = None
    total_analyzed: int = 0
    total_eligible: int = 0
    cursor: int = 0
    _resume: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _stop: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _task_handle: asyncio.Task | None = field(default=None, init=False)
    _halting: bool = field(default=False, init=False)
    _last_progress: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.log = task_logger(self.settings.log_dir, self.task.id, self.task.account_id)
        self.counters = Counters(
            sent=self.task.sent_count,
            failed=self.task.failed_count,
            skipped=self.task.skipped_count,
        )
        self.cursor = self.task.last_message_id
        self.total_analyzed = self.task.total_analyzed
        self.total_eligible = self.task.total_eligible
        self.status = self.task.status

    # ---------- lifecycle ----------

    def start(self) -> None:
        self._resume.set()
        self._task_handle = asyncio.create_task(self._run(), name=f"task-{self.task.id}")

    async def wait(self) -> None:
        if self._task_handle:
            await self._task_handle

    async def pause(self) -> None:
        if self.status != "running":
            return
        self._resume.clear()
        self.status = "paused"
        await self.db.set_task_status(self.task.id, "paused")
        self.log.info("paused by operator")
        await self._notify(force=True)

    async def resume(self) -> None:
        if self.status != "paused":
            return
        self.status = "running"
        await self.db.set_task_status(self.task.id, "running")
        self._resume.set()
        self.log.info("resumed by operator")
        await self._notify(force=True)

    async def stop(self) -> None:
        if self.finished:
            return
        self._stop.set()
        self._resume.set()  # wake a paused loop so it can exit
        self.log.info("stop requested by operator")

    async def halt_for_shutdown(self) -> None:
        """Interrupt without recording a terminal state; the task resumes on restart."""
        self._halting = True
        self._stop.set()
        self._resume.set()

    @property
    def finished(self) -> bool:
        return self.status in TERMINAL_STATES

    # ---------- snapshot for UI ----------

    def snapshot(self) -> dict[str, Any]:
        done = self.counters.sent + self.counters.failed + self.counters.skipped
        remaining = max(self.total_analyzed - done, 0)
        pct = 100.0 if self.total_analyzed == 0 else min(done / self.total_analyzed * 100, 100.0)
        return {
            "task_id": self.task.id,
            "account": self.account_label,
            "source": self.task.source_title,
            "destination": self.task.destination_title,
            "status": self.status,
            "analyzed": self.total_analyzed,
            "eligible": self.total_eligible,
            "sent": self.counters.sent,
            "remaining": remaining,
            "failed": self.counters.failed,
            "skipped": self.counters.skipped,
            "percent": pct,
            "last_error": self.last_error,
        }

    async def _notify(self, force: bool = False) -> None:
        if self.on_update is None:
            return
        now = time.monotonic()
        if not force and now - self._last_progress < self.settings.progress_update_interval:
            return
        self._last_progress = now
        try:
            await self.on_update(self)
        except Exception:  # noqa: BLE001 - UI failures must never stop forwarding
            log.exception("progress update failed for task %s", self.task.id)

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake early if a stop or shutdown is requested."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    # ---------- main loop ----------

    async def _run(self) -> None:
        try:
            flagged = await self.db.mark_interrupted_as_review(self.task.id)
            if flagged:
                self.log.warning("%d message(s) flagged needs_review after restart", len(flagged))

            source = await self._source_chat()
            dest = await self._destination_chat()
            self.log.info("engine started: %s -> %s from message id %s",
                          self.task.source_title, self.task.destination_title, self.cursor)
            await self._notify(force=True)
            await self._loop(source, dest)
        except StopRequested:
            await self._finish("stopped")
        except TaskError as exc:
            await self._fail(str(exc))
        except asyncio.CancelledError:
            self.log.warning("task cancelled")
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.exception("unexpected error")
            await self._fail(f"Unexpected error: {exc}")

    async def _source_chat(self) -> ChatRef:
        try:
            entity = await self.client.get_entity(self.task.source_chat_id)
        except ACCESS_ERRORS as exc:
            raise TaskError("Source is not accessible from this account") from exc
        return ChatRef(entity=entity, chat_id=self.task.source_chat_id,
                       title=self.task.source_title)

    async def _destination_chat(self) -> ChatRef:
        try:
            entity = await self.client.get_entity(self.task.destination_chat_id)
        except ACCESS_ERRORS as exc:
            raise TaskError("Destination is not accessible from this account") from exc
        return ChatRef(entity=entity, chat_id=self.task.destination_chat_id,
                       title=self.task.destination_title)

    async def _loop(self, source: ChatRef, dest: ChatRef) -> None:
        restricted = bool(getattr(source.entity, "noforwards", False))
        batch_size = self.settings.batch_size

        while True:
            await self._resume.wait()
            if self._stop.is_set():
                raise StopRequested

            messages = await self._read_batch(source)
            if messages is None:
                # Network trouble persisted. Pause instead of failing, so Resume retries.
                await self.pause()
                continue
            if not messages:
                await self._finish("completed")
                return

            # Already-recorded messages (any status) are excluded, so a re-read
            # batch after a stop never double-sends or double-counts.
            seen = await self.db.already_recorded_ids(
                self.task.id, source.chat_id, [m.id for m in messages])

            eligible: list[int] = []
            for msg in messages:
                if msg.id in seen:
                    continue
                verdict = classify_message(_facts(msg), source_forward_restricted=restricted)
                if verdict.decision is Decision.FORWARD:
                    eligible.append(msg.id)
                else:
                    await self.db.mark_result(self.task.id, source.chat_id, msg.id,
                                              "skipped", verdict.reason)
                    self.counters.skipped += 1
                    self.log.info("skipped message %s: %s", msg.id, verdict.reason)

            eligible = drop_already_done(eligible, seen)
            held = False
            for chunk in chunk_ids(eligible, batch_size):
                await self._resume.wait()
                if self._stop.is_set():
                    raise StopRequested
                if await self._forward_chunk(source, dest, chunk) is False:
                    held = True
                    break
                await self.db.update_task_progress(
                    self.task.id, self.cursor, self.counters.sent,
                    self.counters.failed, self.counters.skipped,
                )
                await self._notify()

            # Only advance once the whole read batch is recorded. A stop before this
            # point leaves the cursor behind, so the batch is re-read on resume.
            if held:
                # Do not move the cursor: the unsent rest of this read batch is read again
                # on resume. Messages already recorded are excluded, so nothing is re-sent.
                await self.pause()
                continue
            self.cursor = messages[-1].id
            await self.db.update_task_progress(
                self.task.id, self.cursor, self.counters.sent,
                self.counters.failed, self.counters.skipped,
            )
            await self._notify()
            await self._sleep(self.settings.delay_between_batches)
            if self._stop.is_set():
                raise StopRequested

    async def _read_batch(self, source: ChatRef) -> list | None:
        """Read the next batch. Reads have no side effects, so transient network and
        Telegram errors are retried. Returns None if they persist."""
        attempts = self.settings.max_retries_per_batch
        transient = 0
        while True:
            if self._stop.is_set():
                raise StopRequested
            try:
                return [m async for m in self.client.iter_messages(
                    source.entity, reverse=True, min_id=self.cursor,
                    limit=self.settings.batch_size)]
            except FloodWaitError as exc:
                # A FloodWait is Telegram asking us to wait, not a failure: wait the
                # exact time and retry without spending the transient-error budget.
                self.log.warning("FloodWait %ss while reading source", exc.seconds)
                self.last_error = f"FloodWait {exc.seconds}s; waiting"
                await self._notify(force=True)
                await self._sleep(exc.seconds + 1)
            except Exception as exc:  # noqa: BLE001
                if not (is_transport_error(exc) or isinstance(exc, RPCError)):
                    raise
                transient += 1
                if transient >= attempts:
                    break
                self.log.warning("read failed (attempt %d/%d): %s", transient, attempts, exc)
                self.last_error = f"Network issue, retrying ({transient}/{attempts})"
                await self._notify(force=True)
                await self._sleep(min(2 ** transient, 60))
        self.log.error("source read failed after %d attempts; pausing", attempts)
        self.last_error = "Network trouble reading source. Press Resume to retry."
        return None

    async def _forward_chunk(self, source: ChatRef, dest: ChatRef, ids: list[int]) -> None:
        await self.db.mark_pending(self.task.id, source.chat_id, ids)
        try:
            results = await self._forward_with_retries(source, dest, ids)
        except ChatForwardsRestrictedError:
            # Telegram refused the source. Record and skip; never work around it.
            for mid in ids:
                await self.db.mark_result(self.task.id, source.chat_id, mid, "skipped",
                                          SKIP_RESTRICTED)
                self.counters.skipped += 1
            self.log.warning("source restricted by Telegram for %d message(s)", len(ids))
            return
        except (ChatWriteForbiddenError, UserBannedInChannelError) as exc:
            raise TaskError("Destination does not allow this account to post") from exc
        except RPCError as exc:
            reason = f"{type(exc).__name__}: {exc}"[:500]
            for mid in ids:
                await self.db.mark_result(self.task.id, source.chat_id, mid, "failed", reason)
                self.counters.failed += 1
            self.last_error = reason
            self.log.error("batch of %d failed: %s", len(ids), reason)
            return
        except Exception as exc:  # noqa: BLE001
            if not is_transport_error(exc):
                raise
            # The send may or may not have reached Telegram. Never resend automatically:
            # flag these rows for review and pause so the operator decides.
            reason = f"Telegram did not confirm send after retries: {exc}"[:500]
            for mid in ids:
                await self.db.mark_result(self.task.id, source.chat_id, mid, "needs_review", reason)
            self.last_error = "Telegram did not confirm a send; flagged for review. Press Resume."
            self.log.error("send not confirmed for batch of %d after retries; task will pause", len(ids))
            return False

        returned = dict(zip(ids, results))
        for mid in ids:
            dest_msg = returned.get(mid)
            if dest_msg is None:
                await self.db.mark_result(self.task.id, source.chat_id, mid, "failed",
                                          "Telegram returned no copied message")
                self.counters.failed += 1
            else:
                await self.db.mark_result(self.task.id, source.chat_id, mid, "sent",
                                          destination_message_id=dest_msg.id)
                self.counters.sent += 1
        self.log.info("copied batch of %d (sent=%d failed=%d) — source hidden, captions kept",
                      len(ids), self.counters.sent, self.counters.failed)

    async def _copy_one(self, dest: ChatRef, msg: Message) -> Message | None:
        """Send a clean copy of one message: no 'Forwarded from' header, caption kept."""
        caption = msg.text or None
        entities = msg.entities
        if msg.media:
            return await self.client.send_file(
                dest.entity,
                file=msg.media,
                caption=caption,
                formatting_entities=entities,
            )
        if caption:
            return await self.client.send_message(
                dest.entity,
                message=caption,
                formatting_entities=entities,
            )
        return None

    async def _forward_with_retries(self, source: ChatRef, dest: ChatRef, ids: list[int]) -> list:
        """Copy messages one-by-one so the original channel is hidden and captions stay."""
        attempts = self.settings.max_retries_per_batch
        # Fetch the full message objects for these IDs (needed for media + caption).
        messages = await self.client.get_messages(source.entity, ids=ids)
        # get_messages can return None for missing IDs; keep order matching ids.
        by_id = {m.id: m for m in messages if m is not None}
        results: list = []

        for mid in ids:
            msg = by_id.get(mid)
            if msg is None:
                results.append(None)
                continue

            transient = 0
            while True:
                if self._stop.is_set():
                    raise StopRequested
                try:
                    sent = await self._copy_one(dest, msg)
                    results.append(sent)
                    break
                except FloodWaitError as exc:
                    self.log.warning("FloodWait %ss; waiting before retry", exc.seconds)
                    self.last_error = f"FloodWait {exc.seconds}s; waiting"
                    await self._notify(force=True)
                    await self._sleep(exc.seconds + 1)
                except SlowModeWaitError as exc:
                    self.log.warning("slow mode wait %ss", exc.seconds)
                    await self._sleep(exc.seconds + 1)
                except ChatForwardsRestrictedError:
                    raise
                except RPCError as exc:
                    transient += 1
                    self.log.warning("RPC error on attempt %d/%d for msg %s: %s",
                                     transient, attempts, mid, exc)
                    if transient >= attempts:
                        raise
                    await self._sleep(min(2 ** transient, 60))
                except Exception as exc:  # noqa: BLE001
                    if not is_transport_error(exc):
                        raise
                    transient += 1
                    self.log.warning("Telegram unavailable on attempt %d/%d for msg %s: %s",
                                     transient, attempts, mid, exc)
                    self.last_error = f"Telegram busy; retrying ({transient}/{attempts})"
                    if transient >= attempts:
                        raise
                    await self._notify(force=True)
                    await self._sleep(min(30 * transient, 300))

        return results

    async def _finish(self, status: str) -> None:
        if self._halting:
            self.log.info("engine halted for shutdown; status left as %s", self.status)
            return
        self.status = status
        await self.db.set_task_status(self.task.id, status)
        self.log.info("task finished with status %s", status)
        await self._notify(force=True)

    async def _fail(self, message: str) -> None:
        if self._halting:
            return
        self.status = "failed"
        self.last_error = message
        await self.db.set_task_status(self.task.id, "failed", last_error=message)
        self.log.error("task failed: %s", message)
        await self._notify(force=True)


class TaskManager:
    """Creates, controls and restores task runners."""

    def __init__(self, settings: Settings, db: Database,
                 client_for: Callable[[int], TelegramClient],
                 label_for: Callable[[int], str],
                 on_update: ProgressCallback | None = None):
        self.settings = settings
        self.db = db
        self._client_for = client_for
        self._label_for = label_for
        self.on_update = on_update
        self.runners: dict[int, TaskRunner] = {}

    def _runner(self, task: Task) -> TaskRunner:
        return TaskRunner(
            settings=self.settings, db=self.db, client=self._client_for(task.account_id),
            task=task, account_label=self._label_for(task.account_id), on_update=self.on_update,
        )

    async def start_task(self, account_id: int, source: ChatRef, destination: ChatRef,
                         analysis: Analysis, status_chat_id: int | None = None,
                         status_message_id: int | None = None) -> TaskRunner:
        task = await self.db.create_task(
            account_id=account_id,
            source_ref=str(source.chat_id), source_chat_id=source.chat_id,
            source_title=source.title,
            destination_ref=str(destination.chat_id), destination_chat_id=destination.chat_id,
            destination_title=destination.title,
            total_analyzed=analysis.total_analyzed, total_eligible=analysis.total_eligible,
            status_chat_id=status_chat_id, status_message_id=status_message_id,
        )
        runner = self._runner(task)
        self.runners[task.id] = runner
        runner.start()
        return runner

    async def restore_on_startup(self, connected_account_ids: set[int]) -> list[int]:
        """Resume tasks that were 'running' when the process or VPS stopped.
        Paused tasks stay paused until the operator resumes them."""
        restored: list[int] = []
        for task in await self.db.list_tasks(statuses=["running"], limit=1000):
            if task.account_id not in connected_account_ids:
                log.warning("task %s not restored: account %s is not connected",
                            task.id, task.account_id)
                continue
            runner = self._runner(task)
            self.runners[task.id] = runner
            runner.start()
            restored.append(task.id)
        return restored

    def active(self) -> list[TaskRunner]:
        return [r for r in self.runners.values() if not r.finished]

    def get(self, task_id: int) -> TaskRunner | None:
        return self.runners.get(task_id)

    async def shutdown(self, timeout: float = 20.0) -> None:
        """Halt all loops without recording terminal states, so they resume on next start."""
        for runner in self.active():
            await runner.halt_for_shutdown()
        handles = [r.wait() for r in self.runners.values() if r._task_handle]
        if handles:
            try:
                await asyncio.wait_for(asyncio.gather(*handles, return_exceptions=True), timeout)
            except asyncio.TimeoutError:
                log.warning("some task loops did not stop within %ss", timeout)
