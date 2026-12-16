"""Pure eligibility rules for Original Forward mode.

These rules decide which source messages are worth attempting. They never try
to get around Telegram restrictions: if a source disallows forwarding, every
message from it is reported as skipped with that reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Decision(str, Enum):
    FORWARD = "forward"
    SKIP = "skip"


@dataclass(frozen=True)
class MessageFacts:
    """The subset of Telegram message data the eligibility rules need."""

    message_id: int
    is_service: bool = False  # joins, pins, title changes, etc.
    is_empty: bool = False  # deleted or unavailable messages
    has_content: bool = True  # text, media, or anything forwardable


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    reason: str


SKIP_SERVICE = "service message"
SKIP_EMPTY = "deleted or unavailable message"
SKIP_NO_CONTENT = "no forwardable content"
SKIP_RESTRICTED = "source forwarding restricted by Telegram"


def classify_message(facts: MessageFacts, source_forward_restricted: bool = False) -> Verdict:
    """Return whether a single message should be forwarded, and why not if skipped."""
    if source_forward_restricted:
        return Verdict(Decision.SKIP, SKIP_RESTRICTED)
    if facts.is_empty:
        return Verdict(Decision.SKIP, SKIP_EMPTY)
    if facts.is_service:
        return Verdict(Decision.SKIP, SKIP_SERVICE)
    if not facts.has_content:
        return Verdict(Decision.SKIP, SKIP_NO_CONTENT)
    return Verdict(Decision.FORWARD, "eligible")


def summarize_skip_reasons(verdicts: list[Verdict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for verdict in verdicts:
        if verdict.decision is Decision.SKIP:
            counts[verdict.reason] = counts.get(verdict.reason, 0) + 1
    return counts
