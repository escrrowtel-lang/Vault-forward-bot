from vault.policy import (
    SKIP_RESTRICTED,
    SKIP_SERVICE,
    Decision,
    MessageFacts,
    classify_message,
    summarize_skip_reasons,
)


def test_normal_message_is_forwarded():
    v = classify_message(MessageFacts(message_id=1))
    assert v.decision is Decision.FORWARD


def test_service_messages_are_skipped_with_reason():
    v = classify_message(MessageFacts(message_id=2, is_service=True))
    assert v.decision is Decision.SKIP
    assert v.reason == SKIP_SERVICE


def test_restricted_source_skips_everything_and_reports_reason():
    v = classify_message(MessageFacts(message_id=3), source_forward_restricted=True)
    assert v.decision is Decision.SKIP
    assert v.reason == SKIP_RESTRICTED


def test_empty_and_contentless_messages_are_skipped():
    assert classify_message(MessageFacts(message_id=4, is_empty=True)).decision is Decision.SKIP
    assert classify_message(MessageFacts(message_id=5, has_content=False)).decision is Decision.SKIP


def test_skip_reason_summary_counts_only_skips():
    verdicts = [
        classify_message(MessageFacts(message_id=1)),
        classify_message(MessageFacts(message_id=2, is_service=True)),
        classify_message(MessageFacts(message_id=3, is_service=True)),
    ]
    assert summarize_skip_reasons(verdicts) == {SKIP_SERVICE: 2}
