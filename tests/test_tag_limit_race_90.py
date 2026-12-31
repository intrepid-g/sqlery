"""#90: a rival claim between the count of a tag's jobs and our claim does not break its limit.

SQLite takes no lock for a tag, so standalone mode counts again once the claim holds the write
lock, as it does for serial queues (#72). PostgreSQL holds the tag's advisory lock from before
the count until the commit.
"""

import asyncio

import pytest

from tests.test_ready_queue_139 import async_mode  # noqa: F401


def _limit(m, monkeypatch, kind):
    import sqlery.compat as compat

    if kind == "stored":  # set at run time, in the database
        m.backend.set_tag_concurrency_limit("gpu", 1)
        return
    values = {"TAG_CONCURRENCY_LIMITS": {}, "TAG_RATE_LIMITS": {}}
    if kind == "configured":
        values["TAG_CONCURRENCY_LIMITS"] = {"gpu": 1}
    else:
        values["TAG_RATE_LIMITS"] = {"gpu": "1/h"}
    real = compat.get_config
    monkeypatch.setattr(compat, "get_config", lambda n, d=None: values.get(n, real(n, d)))


def _claim(m, claimer, queue):
    if claimer == "sync":
        return m.backend.claim_job([queue], "sync-test")
    return asyncio.run(m.abackend.aclaim_job([queue], "async-test"))


@pytest.mark.parametrize("claimer", ["sync", "async"])
@pytest.mark.parametrize("kind", ["configured", "stored", "rate"])
def test_one_of_two_claims_gets_the_tag(async_mode, monkeypatch, claimer, kind):  # noqa: F811
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    m = async_mode
    _limit(m, monkeypatch, kind)
    jobs = {q: m.new_job(queue_name=q, tags=["gpu"]).id for q in ("ours", "rival")}
    real, rival = SQLAlchemyBackend._tag_limited, []

    def counted(self, *args):
        limited = real(self, *args)
        if not rival:
            rival.append(None)
            rival[0] = m.backend.claim_job(["rival"], "rival-test")
        return limited

    monkeypatch.setattr(SQLAlchemyBackend, "_tag_limited", counted)
    got = {"ours": _claim(m, claimer, "ours"), "rival": rival[0]}

    winner = "ours" if m.pg else "rival"  # PostgreSQL: the rival finds the tag's lock taken
    assert {q: j and j.id for q, j in got.items()} == {
        q: jobs[q] if q == winner else None for q in jobs
    }
    # The other one stays claimable (only our jobs: the PostgreSQL database may hold others).
    assert m.ready() & set(jobs.values()) == {jobs[q] for q in jobs if q != winner}
    if kind != "rate":
        m.finish(got[winner])
        other = "rival" if winner == "ours" else "ours"
        assert _claim(m, claimer, other).id == jobs[other]


def test_an_untagged_job_is_not_counted(async_mode, monkeypatch):  # noqa: F811
    from sqlery.fastapi_sqlery.backend import SQLAlchemyBackend

    m = async_mode
    _limit(m, monkeypatch, "configured")
    jobs = [m.new_job(queue_name="ours"), m.new_job(queue_name="ours", tags=["cpu"])]  # no limit

    def count(*args, **kwargs):
        raise AssertionError("counted")

    monkeypatch.setattr(SQLAlchemyBackend, "_count_tag_in_session", staticmethod(count))
    assert {_claim(m, "sync", "ours").id for _ in jobs} == {job.id for job in jobs}
