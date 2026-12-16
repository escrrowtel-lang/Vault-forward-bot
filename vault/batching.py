"""Pure helpers for splitting message IDs into Telegram-sized batches."""

from __future__ import annotations

from collections.abc import Iterable, Iterator

TELEGRAM_MAX_IDS_PER_CALL = 100


def chunk_ids(ids: Iterable[int], size: int = TELEGRAM_MAX_IDS_PER_CALL) -> Iterator[list[int]]:
    """Yield lists of at most ``size`` IDs, preserving input order.

    Telegram's forwardMessages accepts up to 100 IDs per call, so ``size`` is
    clamped to that limit to avoid producing requests Telegram would reject.
    """
    if size < 1:
        raise ValueError("size must be >= 1")
    size = min(size, TELEGRAM_MAX_IDS_PER_CALL)
    batch: list[int] = []
    for item in ids:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def drop_already_done(ids: Iterable[int], done: set[int]) -> list[int]:
    """Remove IDs already recorded as delivered, keeping order."""
    return [i for i in ids if i not in done]
