"""Tests for issue #54: heartbeat checkpoints, result caching, and dynamic tag concurrency limits."""

from datetime import UTC, datetime, timedelta

import pytest

from sqlery import (
    checkpoint,
    compute_cache_key,
    delete_tag_concurrency_limit,
    get_cached_result,
    get_checkpoint,
    get_tag_concurrency_limits,
    invalidate_cache,
    set_cached_result,
    set_tag_concurrency_limit,
)
from sqlery.core.cache import CACHE_KEY_META, CACHE_TTL_META
from sqlery.core.checkpoint import CHECKPOINT_META_KEY
from sqlery.core.execution import ainvoke_task, invoke_task
from sqlery.fastapi_sqlery import database
from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend


@pytest.fixture
def sa_backend(tmp_path, monkeypatch):
    database.init_database(f"sqlite:///{tmp_path / 'primitives.db'}")
    b = SQLAlchemyBackend()
    import sqlery.compat as compat

    monkeypatch.setattr(compat, "get_backend", lambda: b)
    return b


def _mk_job(b, **kw):
    base = dict(
        task_path="tests.test_workflow_primitives_54._dummy",
        kwargs={},
        queue_name="default",
        priority=0,
        scheduled_at=None,
        max_retries=1,
        retry_backoff=1.0,
        allow_parallel=True,
        timeout_seconds=None,
    )
    base.update(kw)
    return b.create_job(**base)


# ---------------------------------------------------------------------------
# 1. Heartbeat Checkpoints (Temporal-inspired)
# ---------------------------------------------------------------------------


def test_checkpoint_outside_job_raises():
    assert get_checkpoint() is None
    assert get_checkpoint(default={"cursor": 0}) == {"cursor": 0}
    with pytest.raises(RuntimeError, match="running sqlery job"):
        checkpoint({"cursor": 1})


def test_checkpoint_persists_and_resumes_on_retry(sa_backend):
    job = _mk_job(sa_backend)

    def flaky_task():
        prev = get_checkpoint(default={"cursor": 0})
        if prev["cursor"] < 2:
            checkpoint({"cursor": 2, "batch": "b"})
            raise ValueError("worker crashed mid-batch")
        return f"resumed-from-{prev['cursor']}"

    with pytest.raises(ValueError, match="worker crashed"):
        invoke_task(flaky_task, job, (), {})

    # Persisted to DB in job.meta
    reloaded = sa_backend.get_job_by_id(job.id)
    assert reloaded.meta[CHECKPOINT_META_KEY] == {"cursor": 2, "batch": "b"}

    # Retry job inherits meta from failed job
    retry_job = _mk_job(sa_backend, meta=reloaded.meta, parent_job_id=job.id, retry_count=1)
    result = invoke_task(flaky_task, retry_job, (), {})
    assert result == "resumed-from-2"


@pytest.mark.asyncio
async def test_checkpoint_in_async_task(sa_backend):
    job = _mk_job(sa_backend)

    async def async_task():
        checkpoint({"step": "halfway"})
        return get_checkpoint()

    res = await ainvoke_task(async_task, job, (), {})
    assert res == {"step": "halfway"}
    assert sa_backend.get_job_by_id(job.id).meta[CHECKPOINT_META_KEY] == {"step": "halfway"}


# ---------------------------------------------------------------------------
# 2. Result Caching (Prefect-inspired)
# ---------------------------------------------------------------------------


def test_result_cache_hit_miss_expiry_and_invalidate(sa_backend):
    calls = {"n": 0}

    def expensive(x=1):
        calls["n"] += 1
        return {"answer": x * 10, "call": calls["n"]}

    meta = {CACHE_KEY_META: "auto", CACHE_TTL_META: 60}
    j1 = _mk_job(sa_backend, kwargs={"x": 4}, meta=meta)
    r1 = invoke_task(expensive, j1, (), {"x": 4})
    assert r1 == {"answer": 40, "call": 1}
    assert calls["n"] == 1

    # Second run with same task_path + kwargs hits cache and skips execution
    j2 = _mk_job(sa_backend, kwargs={"x": 4}, meta=meta)
    r2 = invoke_task(expensive, j2, (), {"x": 4})
    assert r2 == {"answer": 40, "call": 1}
    assert calls["n"] == 1

    # Explicit invalidation forces re-execution
    key = compute_cache_key(j1.task_path, {"x": 4})
    assert invalidate_cache(key, backend=sa_backend) is True
    assert get_cached_result(key, backend=sa_backend) == (False, None)

    j3 = _mk_job(sa_backend, kwargs={"x": 4}, meta=meta)
    r3 = invoke_task(expensive, j3, (), {"x": 4})
    assert r3 == {"answer": 40, "call": 2}
    assert calls["n"] == 2


def test_result_cache_expired_entry_is_miss(sa_backend):
    sa_backend.set_result_cache(
        "expired-key",
        '{"ok": true}',
        expires_at=datetime.now(UTC) - timedelta(seconds=5),
        task_path="t",
    )
    assert get_cached_result("expired-key", backend=sa_backend) == (False, None)


def test_set_cached_result_with_timedelta(sa_backend):
    set_cached_result("k1", [1, 2, 3], ttl=timedelta(minutes=5), backend=sa_backend)
    hit, val = get_cached_result("k1", backend=sa_backend)
    assert hit is True
    assert val == [1, 2, 3]


# ---------------------------------------------------------------------------
# 3. Dynamic Tag Concurrency Limits (Prefect-inspired)
# ---------------------------------------------------------------------------


def test_dynamic_tag_concurrency_limit_standalone(sa_backend, monkeypatch):
    import sqlery.compat as compat

    real = compat.get_config
    monkeypatch.setattr(
        compat,
        "get_config",
        lambda n, d=None: {"TAG_CONCURRENCY_LIMITS": {"static-only": 2, "api": 5}}.get(
            n, real(n, d)
        ),
    )

    # Set dynamic override for "api" -> 1 (overrides static 5)
    set_tag_concurrency_limit("api", 1, backend=sa_backend)
    limits = get_tag_concurrency_limits(backend=sa_backend)
    assert limits == {"static-only": 2, "api": 1}

    j1 = _mk_job(sa_backend, priority=5, tags=["api"])
    j2 = _mk_job(sa_backend, priority=5, tags=["api"])
    plain = _mk_job(sa_backend, priority=0)

    assert sa_backend.claim_job(["default"], "w1").id == j1.id
    # j2 is blocked by dynamic limit=1; untagged job is claimed instead
    assert sa_backend.claim_job(["default"], "w1").id == plain.id
    assert sa_backend.claim_job(["default"], "w1") is None

    # Raise limit at runtime to 2 -> j2 becomes claimable immediately
    set_tag_concurrency_limit("api", 2, backend=sa_backend)
    assert sa_backend.claim_job(["default"], "w1").id == j2.id

    # Delete dynamic override -> falls back to static config
    assert delete_tag_concurrency_limit("api", backend=sa_backend) is True
    assert get_tag_concurrency_limits(backend=sa_backend)["api"] == 5


@pytest.mark.django_db
def test_workflow_primitives_django_backend(monkeypatch):
    from sqlery.django_sqlery.backend import DjangoBackend

    b = DjangoBackend()
    import sqlery.compat as compat

    monkeypatch.setattr(compat, "get_backend", lambda: b)

    # 1. Checkpoint
    job = b.create_job(
        task_path="tests.test_workflow_primitives_54._dummy",
        kwargs={},
        queue_name="default",
        priority=0,
        scheduled_at=None,
        max_retries=0,
        retry_backoff=1.0,
        allow_parallel=True,
        timeout_seconds=None,
    )
    assert b.save_job_checkpoint(job.id, {"page": 7}) is True
    assert b.get_job_by_id(job.id).meta[CHECKPOINT_META_KEY] == {"page": 7}

    # 2. Result Cache
    set_cached_result("dj-key", {"v": 99}, ttl=60, backend=b)
    assert get_cached_result("dj-key", backend=b) == (True, {"v": 99})
    assert invalidate_cache("dj-key", backend=b) is True
    assert get_cached_result("dj-key", backend=b) == (False, None)

    # 3. Dynamic Tag Concurrency Limits
    set_tag_concurrency_limit("stripe", 3, backend=b)
    assert get_tag_concurrency_limits(backend=b)["stripe"] == 3
    assert delete_tag_concurrency_limit("stripe", backend=b) is True
    assert "stripe" not in get_tag_concurrency_limits(backend=b)
