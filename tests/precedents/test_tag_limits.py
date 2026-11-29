from sqlery.contract.tag_limits import (
    effective_tag_limits,
    tag_at_concurrency_capacity,
    tag_limit_is_valid,
)


def test_tag_limits_accepts_positive_integer_limit():
    assert tag_limit_is_valid(1) is True
    assert tag_limit_is_valid(5) is True


def test_tag_limits_rejects_zero_negative_and_bool_limits():
    assert tag_limit_is_valid(0) is False
    assert tag_limit_is_valid(-2) is False
    assert tag_limit_is_valid(True) is False


def test_tag_limits_blocks_when_running_reaches_limit():
    assert tag_at_concurrency_capacity(2, 2) is True
    assert tag_at_concurrency_capacity(3, 2) is True


def test_tag_limits_allows_when_below_limit_or_unlimited():
    assert tag_at_concurrency_capacity(1, 2) is False
    assert tag_at_concurrency_capacity(10, None) is False


def test_tag_limits_dynamic_overrides_static_for_same_tag():
    assert effective_tag_limits({"api": 5, "db": 2}, {"api": 1, "gpu": 3}) == {
        "api": 1,
        "db": 2,
        "gpu": 3,
    }
