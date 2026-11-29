from sqlery.contract.retry_policy import (
    has_retry_budget,
    retry_delay_seconds,
    retry_is_pending,
)


def test_retry_policy_allows_retry_when_count_is_below_max():
    assert has_retry_budget(0, 3) is True


def test_retry_policy_refuses_retry_when_count_reaches_max():
    assert has_retry_budget(3, 3) is False


def test_retry_policy_refuses_retry_when_max_retries_is_zero():
    assert has_retry_budget(0, 0) is False


def test_retry_policy_recognizes_bare_pending_marker():
    assert retry_is_pending("retry_pending") is True


def test_retry_policy_recognizes_prefixed_pending_marker():
    assert retry_is_pending("retry_pending:timeout") is True


def test_retry_policy_rejects_settled_termination_reason():
    assert retry_is_pending("timeout") is False
    assert retry_is_pending(None) is False


def test_retry_policy_doubles_backoff_per_attempt():
    assert retry_delay_seconds(0, 5.0) == 5.0
    assert retry_delay_seconds(2, 5.0) == 20.0


def test_retry_policy_caps_delay_at_backoff_max():
    assert retry_delay_seconds(4, 10.0, retry_backoff_max=60.0) == 60.0
