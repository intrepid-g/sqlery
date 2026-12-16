"""Rolling-window live throughput tracker for the sqlery dashboard.

Computes jobs/sec and jobs/min for enqueued, completed, and failed jobs
continuously while the dashboard is open, maintaining a ring buffer of
samples for sparklines and live rate cards.
"""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import asdict, dataclass


@dataclass
class ThroughputSample:
    ts: float
    enqueued_total: int
    completed_total: int
    failed_total: int
    queued: int
    running: int
    enqueued_per_sec: float = 0.0
    completed_per_sec: float = 0.0
    failed_per_sec: float = 0.0

    @property
    def processed_per_sec(self) -> float:
        return self.completed_per_sec + self.failed_per_sec

    def to_dict(self) -> dict:
        d = asdict(self)
        d["processed_per_sec"] = round(self.processed_per_sec, 3)
        d["enqueued_per_min"] = round(self.enqueued_per_sec * 60.0, 2)
        d["completed_per_min"] = round(self.completed_per_sec * 60.0, 2)
        d["failed_per_min"] = round(self.failed_per_sec * 60.0, 2)
        d["processed_per_min"] = round(self.processed_per_sec * 60.0, 2)
        return d


class ThroughputTracker:
    """Thread-safe rolling throughput calculator.

    Call ``record(enqueued_total, completed_total, failed_total, queued, running)``
    on each poll/tick. Negative counter deltas (e.g. after a purge/clear) are
    clamped to 0 so rates never go negative.
    """

    def __init__(self, max_samples: int = 60, window_seconds: float = 60.0) -> None:
        self._max_samples = max_samples
        self._window_seconds = window_seconds
        self._samples: collections.deque[ThroughputSample] = collections.deque(maxlen=max_samples)
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()

    def record(
        self,
        *,
        enqueued_total: int,
        completed_total: int,
        failed_total: int,
        queued: int = 0,
        running: int = 0,
        now: float | None = None,
    ) -> dict:
        ts = time.time() if now is None else float(now)
        with self._lock:
            enq_rate = 0.0
            comp_rate = 0.0
            fail_rate = 0.0

            if self._samples:
                prev = self._samples[-1]
                dt = ts - prev.ts
                if dt > 0.05:
                    enq_rate = max(0, enqueued_total - prev.enqueued_total) / dt
                    comp_rate = max(0, completed_total - prev.completed_total) / dt
                    fail_rate = max(0, failed_total - prev.failed_total) / dt
                else:
                    # Too close to previous sample; reuse previous rates
                    enq_rate = prev.enqueued_per_sec
                    comp_rate = prev.completed_per_sec
                    fail_rate = prev.failed_per_sec

            sample = ThroughputSample(
                ts=ts,
                enqueued_total=int(enqueued_total),
                completed_total=int(completed_total),
                failed_total=int(failed_total),
                queued=int(queued),
                running=int(running),
                enqueued_per_sec=round(enq_rate, 3),
                completed_per_sec=round(comp_rate, 3),
                failed_per_sec=round(fail_rate, 3),
            )
            self._samples.append(sample)
            return self._build_summary_locked()

    def snapshot(self) -> dict:
        with self._lock:
            return self._build_summary_locked()

    def _build_summary_locked(self) -> dict:
        if not self._samples:
            return {
                "enqueued_per_sec": 0.0,
                "completed_per_sec": 0.0,
                "failed_per_sec": 0.0,
                "processed_per_sec": 0.0,
                "enqueued_per_min": 0.0,
                "completed_per_min": 0.0,
                "failed_per_min": 0.0,
                "processed_per_min": 0.0,
                "window_seconds": self._window_seconds,
                "sample_count": 0,
                "history": [],
            }

        latest = self._samples[-1]
        cutoff = latest.ts - self._window_seconds
        window = [s for s in self._samples if s.ts >= cutoff]

        if len(window) >= 2:
            first = window[0]
            dt = latest.ts - first.ts
            if dt > 0.05:
                avg_enq = max(0, latest.enqueued_total - first.enqueued_total) / dt
                avg_comp = max(0, latest.completed_total - first.completed_total) / dt
                avg_fail = max(0, latest.failed_total - first.failed_total) / dt
            else:
                avg_enq = latest.enqueued_per_sec
                avg_comp = latest.completed_per_sec
                avg_fail = latest.failed_per_sec
        else:
            avg_enq = latest.enqueued_per_sec
            avg_comp = latest.completed_per_sec
            avg_fail = latest.failed_per_sec

        avg_proc = avg_comp + avg_fail
        return {
            "enqueued_per_sec": round(avg_enq, 3),
            "completed_per_sec": round(avg_comp, 3),
            "failed_per_sec": round(avg_fail, 3),
            "processed_per_sec": round(avg_proc, 3),
            "enqueued_per_min": round(avg_enq * 60.0, 2),
            "completed_per_min": round(avg_comp * 60.0, 2),
            "failed_per_min": round(avg_fail * 60.0, 2),
            "processed_per_min": round(avg_proc * 60.0, 2),
            "instant_completed_per_sec": latest.completed_per_sec,
            "instant_failed_per_sec": latest.failed_per_sec,
            "window_seconds": self._window_seconds,
            "sample_count": len(self._samples),
            "history": [
                {
                    "ts": round(s.ts, 2),
                    "enqueued_rate": s.enqueued_per_sec,
                    "completed_rate": s.completed_per_sec,
                    "failed_rate": s.failed_per_sec,
                    "queued": s.queued,
                    "running": s.running,
                }
                for s in self._samples
            ],
        }
