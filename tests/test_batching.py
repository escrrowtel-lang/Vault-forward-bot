import pytest

from vault.batching import chunk_ids, drop_already_done


def test_chunks_respect_100_limit_and_order():
    ids = list(range(1, 251))
    chunks = list(chunk_ids(ids))
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert [i for c in chunks for i in c] == ids


def test_requested_size_is_clamped_to_telegram_limit():
    chunks = list(chunk_ids(range(1, 301), size=500))
    assert max(len(c) for c in chunks) == 100


def test_small_and_empty_inputs():
    assert list(chunk_ids([])) == []
    assert list(chunk_ids([7])) == [[7]]


def test_invalid_size_rejected():
    with pytest.raises(ValueError):
        list(chunk_ids([1], size=0))


def test_drop_already_done_keeps_order():
    assert drop_already_done([5, 3, 9, 1], {3, 1}) == [5, 9]
