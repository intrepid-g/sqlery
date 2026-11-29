from datetime import UTC, datetime

from sqlery.contract.result_cache import (
    cache_entry_is_fresh,
    cache_ttl_is_valid,
    uses_auto_cache_key,
)


def test_result_cache_treats_entry_without_expiry_as_fresh():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    assert cache_entry_is_fresh(None, now) is True


def test_result_cache_treats_future_expiry_as_fresh():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    expires = datetime(2026, 11, 29, 12, 1, tzinfo=UTC)
    assert cache_entry_is_fresh(expires, now) is True


def test_result_cache_treats_past_or_equal_expiry_as_stale():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    assert cache_entry_is_fresh(now, now) is False
    assert cache_entry_is_fresh(datetime(2026, 11, 29, 11, 59, tzinfo=UTC), now) is False


def test_result_cache_accepts_positive_or_none_ttl():
    assert cache_ttl_is_valid(60.0) is True
    assert cache_ttl_is_valid(None) is True


def test_result_cache_rejects_zero_or_negative_ttl():
    assert cache_ttl_is_valid(0.0) is False
    assert cache_ttl_is_valid(-5.0) is False


def test_result_cache_uses_auto_key_when_explicitly_auto_or_ttl_only():
    assert uses_auto_cache_key("auto", 60.0) is True
    assert uses_auto_cache_key(None, 60.0) is True
    assert uses_auto_cache_key("custom-key", 60.0) is False
