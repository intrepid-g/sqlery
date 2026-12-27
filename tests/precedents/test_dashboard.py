"""Precedents for the Dashboard party."""

from datetime import UTC, datetime, timedelta

import pytest

from sqlery.contract import dashboard


# --- DSH-1: snapshot cache freshness ----------------------------------------------------


def test_a_cached_snapshot_is_fresh_within_its_ttl_for_the_same_stuck_threshold():
    assert dashboard.snapshot_cache_is_fresh(
        cached_at=100.0,
        cached_threshold=300,
        requested_threshold=300,
        ttl_seconds=0.75,
        now_monotonic=100.5,
    )


def test_a_cached_snapshot_expires_once_its_ttl_has_elapsed():
    assert not dashboard.snapshot_cache_is_fresh(
        cached_at=100.0,
        cached_threshold=300,
        requested_threshold=300,
        ttl_seconds=0.75,
        now_monotonic=100.75,
    )


def test_a_cached_snapshot_is_not_reused_for_a_different_stuck_threshold():
    assert not dashboard.snapshot_cache_is_fresh(
        cached_at=100.0,
        cached_threshold=300,
        requested_threshold=60,
        ttl_seconds=0.75,
        now_monotonic=100.1,
    )


def test_a_zero_or_negative_cache_ttl_disables_snapshot_reuse():
    assert not dashboard.snapshot_cache_is_fresh(
        cached_at=100.0,
        cached_threshold=300,
        requested_threshold=300,
        ttl_seconds=0.0,
        now_monotonic=100.0,
    )


# --- DSH-2: explorer pagination bounds --------------------------------------------------


def test_page_window_clamps_limits_between_one_and_two_hundred_and_never_allows_negative_offset():
    assert dashboard.clamp_page_window(0, -10) == (dashboard.MIN_PAGE_LIMIT, 0)
    assert dashboard.clamp_page_window(999, 50) == (dashboard.MAX_PAGE_LIMIT, 50)
    assert dashboard.clamp_page_window(25, 10) == (25, 10)


# --- DSH-3: lifecycle status normalization ----------------------------------------------


def test_known_lifecycle_statuses_normalize_case_and_whitespace():
    assert dashboard.normalize_lifecycle_status("  FAILED ") == "failed"
    assert dashboard.normalize_lifecycle_status("Scheduled") == "scheduled"


def test_unknown_or_blank_lifecycle_status_falls_back_to_all():
    assert dashboard.normalize_lifecycle_status(None) == "all"
    assert dashboard.normalize_lifecycle_status("") == "all"
    assert dashboard.normalize_lifecycle_status("bogus") == "all"


# --- DSH-4: deferred/scheduled classification -------------------------------------------


def test_a_queued_job_with_a_future_scheduled_at_is_scheduled():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    assert dashboard.is_scheduled_for_future("queued", now + timedelta(seconds=1), now)


def test_a_due_or_non_queued_job_is_not_scheduled_for_future():
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    assert not dashboard.is_scheduled_for_future("queued", now, now)
    assert not dashboard.is_scheduled_for_future("queued", None, now)
    assert not dashboard.is_scheduled_for_future("running", now + timedelta(minutes=5), now)


# --- DSH-5: queue wait time -------------------------------------------------------------


def test_queue_wait_is_measured_from_created_at_to_started_at():
    t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert dashboard.queue_wait_seconds(
        status="running",
        created_at=t0,
        scheduled_at=None,
        started_at=t0 + timedelta(seconds=12.5),
        now=t0 + timedelta(seconds=20),
    ) == pytest.approx(12.5)


def test_queue_wait_for_a_deferred_job_starts_counting_at_scheduled_at():
    t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    sched = t0 + timedelta(minutes=5)
    started = sched + timedelta(seconds=4)
    assert dashboard.queue_wait_seconds(
        status="success",
        created_at=t0,
        scheduled_at=sched,
        started_at=started,
        now=started + timedelta(seconds=10),
    ) == pytest.approx(4.0)


def test_a_job_still_waiting_for_a_future_schedule_has_no_queue_wait_yet():
    t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert (
        dashboard.queue_wait_seconds(
            status="queued",
            created_at=t0,
            scheduled_at=t0 + timedelta(hours=1),
            started_at=None,
            now=t0 + timedelta(minutes=1),
        )
        is None
    )


# --- DSH-6 & DSH-7: execution duration and running elapsed ------------------------------


def test_execution_duration_prefers_recorded_duration_then_falls_back_to_timestamps():
    t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert dashboard.execution_duration_seconds(t0, t0 + timedelta(seconds=10), 4.2) == pytest.approx(4.2)
    assert dashboard.execution_duration_seconds(t0, t0 + timedelta(seconds=10), None) == pytest.approx(10.0)
    assert dashboard.execution_duration_seconds(t0, None, None) is None


def test_running_elapsed_seconds_applies_only_to_running_jobs():
    t0 = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert dashboard.running_elapsed_seconds("running", t0, t0 + timedelta(seconds=15)) == 15
    assert dashboard.running_elapsed_seconds("success", t0, t0 + timedelta(seconds=15)) is None


# --- DSH-8: stuck job verdict -----------------------------------------------------------


def test_a_running_job_on_a_dead_worker_is_stuck_because_of_dead_worker():
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert (
        dashboard.stuck_reason(
            started_at=now - timedelta(seconds=5),
            worker_id="w-dead",
            dead_worker_ids={"w-dead"},
            threshold_seconds=300,
            now=now,
        )
        == "dead_worker"
    )


def test_a_running_job_past_the_threshold_is_stuck_with_its_age_reason():
    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    assert (
        dashboard.stuck_reason(
            started_at=now - timedelta(seconds=300),
            worker_id="w-alive",
            dead_worker_ids=set(),
            threshold_seconds=300,
            now=now,
        )
        == "running_over_300s"
    )
    assert (
        dashboard.stuck_reason(
            started_at=now - timedelta(seconds=299),
            worker_id="w-alive",
            dead_worker_ids=set(),
            threshold_seconds=300,
            now=now,
        )
        is None
    )


# --- DSH-9: system health status --------------------------------------------------------


def test_system_health_is_clogged_when_jobs_are_stuck_or_all_workers_are_dead_with_backlog():
    assert dashboard.system_health_status(1, 0, 0, 2, 0) == dashboard.HEALTH_CLOGGED
    assert dashboard.system_health_status(0, 5, 0, 2, 2) == dashboard.HEALTH_CLOGGED


def test_system_health_is_degraded_when_failed_jobs_or_dead_workers_exist_without_clog():
    assert dashboard.system_health_status(0, 0, 1, 2, 0) == dashboard.HEALTH_DEGRADED
    assert dashboard.system_health_status(0, 0, 0, 2, 1) == dashboard.HEALTH_DEGRADED


def test_system_health_is_healthy_when_no_stuck_failed_or_dead_workers_exist():
    assert dashboard.system_health_status(0, 10, 0, 2, 0) == dashboard.HEALTH_HEALTHY


# --- DSH-10 & DSH-11: error preview and search matching ---------------------------------


def test_error_preview_truncates_list_views_and_preserves_full_text_for_inspector():
    long_err = "x" * 500
    assert len(dashboard.error_preview(long_err, include_detail=False)) == dashboard.ERROR_PREVIEW_CHARS
    assert len(dashboard.error_preview(long_err, include_detail=True)) == 500


def test_job_search_matches_case_insensitively_across_id_task_name_queue_error_and_tags():
    assert dashboard.matches_job_search("billing", "42", "app.charge", None, "billing", "", [])
    assert dashboard.matches_job_search("VIP", "42", "app.charge", None, "default", "", ["vip-tier"])
    assert dashboard.matches_job_search("42", "42", "app.charge", None, "default", "", [])
    assert not dashboard.matches_job_search("missing", "42", "app.charge", None, "default", "", [])
