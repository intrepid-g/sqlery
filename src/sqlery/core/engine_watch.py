"""Watches the native worker engine from Python: alarms, and the switch back to Python (#97).

A dead or hanging engine cannot report itself, so nothing here is asked of it.

Who sees what:

===================  =====================================================================
Fault                Seen by
===================  =====================================================================
Engine not used      The launcher (``sqlery.native.launch``), in every way of starting a
                     worker: it writes each start and its reason down.
Engine crashed       1. The engine's Python host, its child, beside every native worker,
                     with a daemon or without: it sees the channel close, whether that was
                     a clean stop, and usually the exit status. 2. The daemon's pool, for
                     workers it started: the exit status. 3. When the host died as well (a
                     killed container, a power cut), nobody sees the exit. The next start
                     on the node, or the daemon there, infers it: a start that never ended,
                     whose process is gone and whose worker row was not signed off.
Engine silent        The daemon, or a dashboard or monitor that asks for the alarms: the
                     worker row has no fresh heartbeat. Whether the process exists can be
                     told on its own node only.
Queue stalled,       The daemon, or a dashboard or monitor that asks for the alarms.
more failures
===================  =====================================================================

So a worker without a daemon is watched for silence, stalls and failures only while something
reads the alarms: an open dashboard, or a monitor polling the JSON at least every two minutes.

A project that does not ask for the native engine writes nothing here and runs no query in its
workers and daemons; its dashboard finds two empty tables.
"""

from __future__ import annotations

import logging
import math
import os
import re
import signal
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator

from ..compat import get_config, is_django_mode

logger = logging.getLogger("sqlery.native")

NOT_USED = "engine_not_used"
CRASHED = "engine_crashed"
SILENT = "engine_silent"
STALLED = "queue_stalled"
FAILURES = "more_failures"
SWITCHED = "engine_switched_off"

STOPPED, CRASH, HUNG, UNKNOWN = "stopped", "crashed", "hung", "unknown"
COUNTED = (CRASH, HUNG)

NATIVE, PYTHON = "native", "python"
#: ``reason`` of a start that the switch sent to Python; it has an alarm of its own.
SWITCH_REASON = "the native engine is switched off on this node after repeated crashes"

CRASH_LIMIT = 10
CRASH_WINDOW_HOURS = 24.0

KEEP_DAYS = 7
MAX_RUNS = 5000
#: Two looks further apart than this are no continuous watch.
MAX_GAP_SECONDS = 150.0
#: How long a crash stays an open alarm once another worker does the work.
CRASH_SETTLED_SECONDS = 600.0
#: A start without a worker row is still starting.
START_SECONDS = 60.0
STALL_SECONDS = 60.0
FAILURE_CHECK_SECONDS = 300.0
FAILURE_ATTEMPTS = 20_000
FAILURE_BUCKET_SECONDS = 900
FAILURE_MIN_JOBS = 50  # per engine, in periods when both ran the task
FAILURE_MIN_RATIO = 1.5
FAILURE_OPEN_Z, FAILURE_CLOSE_Z = 4.0, 2.0
REPLACE_SECONDS = 2.0  # of a daemon cycle


# ---------------------------------------------------------------------------
# Rules (no input or output)
# ---------------------------------------------------------------------------


def judge_exit(code: int | None, told: bool) -> str:
    """How a native worker ended. ``code`` is negative for a signal, None when not seen.

    SIGTERM, SIGINT and SIGHUP are requests to stop, also when they came before the engine
    had its handlers. SIGKILL from outside (the kernel's OOM killer, ``docker kill``, an
    operator's ``kill -9``) looks the same whoever sent it and counts as a crash, unless
    sqlery itself sent it.
    """
    stops = (0, -signal.SIGTERM, -signal.SIGINT, -signal.SIGHUP)
    return STOPPED if told or code in stops else CRASH


def describe_exit(code: int | None) -> str:
    if code is None:
        return "exit status not seen"
    if code >= 0:
        return f"exit status {code}"
    try:
        return f"killed by {signal.Signals(-code).name}"
    except ValueError:
        return f"killed by signal {-code}"


def counted_crashes(
    runs: Iterable[Any],
    node_id: str,
    version: str,
    now: datetime,
    hours: float,
    reset: datetime | None,
) -> list:
    """The crashes of this engine version on this node in the window, since the last reset."""
    after = now - timedelta(hours=hours)
    return [
        r
        for r in runs
        if r.node_id == node_id
        and r.engine == NATIVE
        and r.version == version
        and r.ended in COUNTED
        and r.ended_at > after
        and (reset is None or r.ended_at > reset)
    ]


def compare_failures(strata: Iterable[tuple[int, int, int, int]]) -> dict:
    """Cochran-Mantel-Haenszel: do jobs fail more often under the native engine?

    Each stratum is one task in one queue in one quarter of an hour, as ``(native jobs, of
    them bad, other jobs, of them bad)``. Strata in which only one engine ran say nothing and
    are left out, so a task that always fails, or a bad hour, does not count against the
    engine that happened to run it. ``z`` is the one-sided statistic with continuity
    correction and ``ratio`` the Mantel-Haenszel risk ratio.
    """
    native = other = native_bad = other_bad = 0
    expected = variance = above = below = 0.0
    lowest = 0.0
    for n1, bad1, n0, bad0 in strata:
        total, bad = n1 + n0, bad1 + bad0
        if not n1 or not n0:
            continue
        native, native_bad = native + n1, native_bad + bad1
        other, other_bad = other + n0, other_bad + bad0
        expected += n1 * bad / total
        lowest += max(0, bad - n0)
        variance += n1 * n0 * bad * (total - bad) / (total * total * (total - 1))
        above += bad1 * n0 / total
        below += bad0 * n1 / total
    excess = native_bad - expected
    z = (excess - 0.5) / math.sqrt(variance) if variance > 0 and excess > 0.5 else 0.0
    enough = (
        min(native, other) >= FAILURE_MIN_JOBS
        and expected - lowest >= 5  # Mantel and Fleiss: the normal approximation holds
    )
    ratio = above / below if below else (math.inf if above else 1.0)
    return {
        "native_jobs": native,
        "native_bad": native_bad,
        "other_jobs": other,
        "other_bad": other_bad,
        "z": z if enough else 0.0,
        "ratio": ratio,
        "clear": enough and z >= FAILURE_OPEN_Z and ratio >= FAILURE_MIN_RATIO,
        "gone": not enough or z < FAILURE_CLOSE_Z,
    }


_URL_LOGIN = re.compile(r"(\w[\w+.-]*://)[^\s/@]*@")
_PASSWORD = re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api_?key)(\s*[=:]\s*)\S+")


def without_secrets(reason: str) -> str:
    """A reason fit for the dashboard and the log: no login of a URL, no password, not long."""
    reason = _PASSWORD.sub(r"\1\2***", _URL_LOGIN.sub(r"\1***@", reason))
    return reason if len(reason) <= 500 else reason[:497] + "..."


def describe(kind: str, node: str, d: dict) -> tuple[str, str, str]:
    """``(title, what happened, what to do)``. Plain text: the dashboards escape it."""
    many = "s" if len(d.get("workers", ())) != 1 else ""
    if kind == NOT_USED:
        return (
            "Native engine not in use",
            f"WORKER_ENGINE asks for the native engine, but {len(d['workers'])} worker{many} on "
            f"{node} run{'' if many else 's'} the Python engine: {d['reason']}.",
            "Jobs run as usual. Remove the reason and restart the workers, or set "
            'WORKER_ENGINE to "python".',
        )
    if kind == CRASHED:
        how = (
            "was killed by the daemon because it hung"
            if d.get("hung")
            else "ended without being told to"
        )
        limit = (
            f" After {d['limit']} the node goes back to the Python engine." if d["limit"] else ""
        )
        return (
            "Native engine crashed",
            f"A native worker on {node} {how} ({d['exit']}). Crashes: {d['last_hour']} in the last "
            f"hour, {d['in_window']} in the last {d['window_hours']:g} hours.{limit}",
            "Read the worker's log from that time. SIGKILL often means that the machine or "
            'container ran out of memory. To stop using the engine, set WORKER_ENGINE to "python" '
            "and restart the workers.",
        )
    if kind == SWITCHED:
        left = d.get("still_native") or []
        more = (
            f" Still on the native engine until they are restarted: {', '.join(left)}."
            if left
            else ""
        )
        return (
            "Native engine switched off",
            f"Workers on {node} went back to the Python engine after {d['crashes']} crashes of the "
            f"native engine within {d['window_hours']:g} hours (the last one: {d['exit']}).{more}",
            "Find the cause in the workers' logs. The native engine is not tried again until you "
            "reset it (the button here, `sqlery engine reset`, or `manage.py sqlery_engine reset`) "
            "or install another version of it.",
        )
    if kind == SILENT:
        seen = {
            True: "Its process exists.",
            None: "Whether its process still exists cannot be seen from here.",
        }[d.get("process")]
        return (
            "Native engine silent",
            f"A native worker on {node} has sent no heartbeat since {d['since']}. {seen}",
            "A worker that a daemon started is ended and replaced by it. Restart any other one "
            "yourself, and check that the node can reach the database.",
        )
    if kind == STALLED:
        return (
            "Queue stalled",
            f"Queue {d['queue']} has jobs that are due, a native worker on {node} is idle, and "
            f"nothing has started for {d['seconds']} seconds (oldest job: {d['job_id']}).",
            'Restart the worker. If the queue stalls again, set WORKER_ENGINE to "python" and '
            "report the problem.",
        )
    return (
        "More failures than with Python",
        f"{d['native_bad']} of {d['native_jobs']} jobs failed or crashed under the native engine, "
        f"{d['other_bad']} of {d['other_jobs']} under Python, for the same tasks at the same time.",
        f"Compare the errors of these tasks: {', '.join(d['tasks'])}. If they come from the "
        'engine, set WORKER_ENGINE to "python" and report the problem.',
    )


# ---------------------------------------------------------------------------
# Surroundings
# ---------------------------------------------------------------------------


def _store() -> Any:
    global _stores
    django = is_django_mode()
    if django not in _stores:
        if django:
            from ..django_sqlery.engine_store import DjangoEngineStore as store
        else:
            from ..fastapi_sqlery.engine_store import StandaloneEngineStore as store
        _stores[django] = store()
    return _stores[django]


_stores: dict[bool, Any] = {}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def node_id() -> str:
    return os.environ.get("NODE_ID", socket.gethostname())


def worker_name(run: Any) -> str:
    return f"worker_{run.node_id}_{run.pid}"


def _number(name: str, default: float) -> float:
    own = os.environ.get(f"SQLERY_{name}", "").strip() if name.startswith("NATIVE_") else ""
    raw = own or get_config(name, default)
    try:
        value = float(raw)
        return value if value >= 0 else default
    except (TypeError, ValueError):
        return default


def crash_limit() -> int:
    """``NATIVE_ENGINE_CRASH_LIMIT``; 0 never switches."""
    return int(_number("NATIVE_ENGINE_CRASH_LIMIT", CRASH_LIMIT))


def crash_window_hours() -> float:
    return _number("NATIVE_ENGINE_CRASH_WINDOW_HOURS", CRASH_WINDOW_HOURS) or CRASH_WINDOW_HOURS


def _alive_timeout() -> float:
    return _number("WORKER_ALIVE_TIMEOUT", 30.0) or 30.0


def _stat(pid: int) -> list[str] | None:
    """The fields of ``/proc/<pid>/stat`` from the state on."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None


def process_start(pid: int) -> int | None:
    fields = _stat(pid)
    return int(fields[19]) if fields else None


def pid_space() -> str:
    """Names the PID namespace: only processes of the same one can be looked up."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return ""


def _process_exists(run: Any) -> bool | None:
    """Is the run's process still there, and not another with its PID? None: no telling.

    Containers may share a node's name and not its processes, so a missing PID proves
    something only where the run was started.
    """
    if run.node_id != node_id() or not run.pid_space or run.pid_space != pid_space():
        return None
    fields = _stat(run.pid)
    if not fields or fields[0] in "ZX":
        return False
    return run.process_start is None or int(fields[19]) == run.process_start


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """Raise TimeoutError after ``seconds``, also out of a connect to a silent server."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def expired(signum, frame):
        raise TimeoutError(f"the database did not answer within {seconds:g} s")

    before = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


# ---------------------------------------------------------------------------
# Starts and ends
# ---------------------------------------------------------------------------


def add_start(
    queues: list[str], version: str, reason: str | None, pid: int | None = None
) -> int | None:
    """Write down that this process is about to run ``queues``; ``reason`` means in Python.

    ``pid`` says which process, if another one asks for it.
    """
    pid = pid or os.getpid()
    store = _store()
    if not store.available():
        return None
    now = utcnow()
    store.prune(now - timedelta(days=KEEP_DAYS) - timedelta(hours=crash_window_hours()))
    return store.add_run(
        node_id=node_id(),
        pid=pid,
        process_start=process_start(pid),
        pid_space=pid_space(),
        queues=list(queues),
        engine=PYTHON if reason else NATIVE,
        version=version,
        reason=without_secrets(reason or ""),
        started_at=now,
    )


def stay_in_python(run_id: int, reason: str) -> None:
    """The start that :func:`add_start` wrote down as native could not be made."""
    _store().update_run(run_id, engine=PYTHON, reason=without_secrets(reason))


def note_end(pid: int, code: int | None, hung: bool = False, unsure: bool = False) -> None:
    """Record how the native worker ``pid`` of this node ended, if nobody has.

    Without a status it is a crash, or with ``unsure`` unknown: no alarm, and not counted.

    A witness of the exit status corrects one that only saw the process gone.
    """
    store = _store()
    if not store.available():
        return
    node = node_id()
    run = next(iter(store.runs_at(node, pid)), None)
    if run is None or run.engine != NATIVE:
        return
    ended = HUNG if hung else judge_exit(code, run.told_at is not None)
    if unsure and code is None and ended == CRASH:
        ended = UNKNOWN
    if store.update_run(run.id, only_open=True, ended=ended, exit_code=code, ended_at=utcnow()):
        logger.info(f"{worker_name(run)}: the native engine {ended} ({describe_exit(code)})")
    elif code is None:
        pass
    elif run.ended == HUNG and run.exit_code is None:
        # The daemon has killed a hung worker: that it then ends as told changes nothing.
        ended = HUNG
        store.update_run(run.id, exit_code=code)
    elif run.exit_code is None or run.exit_code == 0 and code:
        # An orderly end for the host can still be an error for whoever waits for the process.
        store.update_run(run.id, ended=ended, exit_code=code)
    if ended in COUNTED:
        check_switch(store, node, utcnow())


def note_told(pids: Iterable[int], node: str | None = None) -> None:
    """sqlery is about to stop these workers of this node: whatever follows is no crash."""
    try:
        store = _store()
        pids = [p for p in pids if p]
        if pids and store.available():
            store.tell(node or node_id(), pids, utcnow())
    except Exception as e:
        logger.warning(f"Could not note a planned stop of workers: {type(e).__name__}")


def note_end_from_host(pid: int, ending: bool, status: int | None, was_started: bool) -> None:
    """The engine's host: its channel has closed. Never raises, and never takes long."""
    code = status if ending else 0
    try:
        # A clean stop waits two seconds for the host. After a crash nobody waits.
        with time_limit(5.0 if ending else 1.0):
            note_end(pid, code, unsure=not was_started)
            if ending:
                Watch().look(only_events=True)  # there may be no daemon to log the alarm
    except Exception as e:
        logger.warning(f"Could not record the end of the native engine: {type(e).__name__}")


def _open_alarm(store: Any, kind: str, key: str, node: str, details: dict, now: datetime) -> None:
    key = f"{kind}:{key}"[:255]
    if store.open_alarm(kind=kind, key=key, node_id=node, details=details, started_at=now):
        title, what, _ = describe(kind, node, details)
        logger.error(f"Alarm: {title}. {what}")


def _switch_of(alarms: Iterable[Any], node: str) -> Any | None:
    return next(
        (a for a in alarms if a.kind == SWITCHED and a.node_id == node and not a.ended_at), None
    )


def _last_reset(alarms: Iterable[Any], node: str) -> datetime | None:
    ends = [a.ended_at for a in alarms if a.kind == SWITCHED and a.node_id == node and a.ended_at]
    return max(ends, default=None)


def check_switch(store: Any, node: str, now: datetime) -> Any | None:
    """The node's switch, after turning it on if the crashes have reached the limit.

    Every witness calls this after its crash is committed, so of two that come at the same
    moment the later one counts both. The unique key lets one of them turn it on.
    """
    hours = crash_window_hours()
    since = now - timedelta(hours=hours)
    alarms = store.alarms(since)
    switch, limit = _switch_of(alarms, node), crash_limit()
    if switch is not None or not limit:
        return switch
    runs = [r for r in store.runs(since, MAX_RUNS) if r.node_id == node and r.engine == NATIVE]
    if not runs:
        return None
    crashes = counted_crashes(runs, node, runs[0].version, now, hours, _last_reset(alarms, node))
    if len(crashes) < limit:
        return None
    last = max(crashes, key=lambda r: r.ended_at)
    details = {
        "crashes": len(crashes),
        "window_hours": hours,
        "version": last.version,
        "exit": describe_exit(last.exit_code),
        "workers": [worker_name(last)],
        "still_native": [],
    }
    _open_alarm(store, SWITCHED, node, node, details, now)
    return _switch_of(store.alarms(since), node)


def may_start(version: str, pid: int | None = None) -> bool:
    """The launcher's question before each native start. Raises when the database is away.

    It first settles the earlier starts of this node whose process is gone without a word: with
    no daemon, this is where a killed container or a power cut is counted.
    """
    store = _store()
    if not store.available():
        logger.warning(
            "The native engine runs unwatched: the tables of its alarms are missing. "
            "Run sqlery's migrations"
        )
        return True
    now, node = utcnow(), node_id()
    runs = store.runs(now - timedelta(hours=crash_window_hours()), MAX_RUNS)
    _settle(store, runs, now, starting=pid or os.getpid())
    switch = check_switch(store, node, now)
    if switch is None:
        return True
    if switch.details.get("version") == version:
        return False
    _end_switch(store, switch, "another engine version was installed", now)
    return True


def _end_switch(store: Any, switch: Any, why: str, now: datetime) -> bool:
    details = {**switch.details, "ended_by": why}
    done = store.update_alarm(switch.id, ended_at=now, details=details)
    if done:
        logger.warning(f"The native engine is allowed again on {switch.node_id}: {why}")
    return done


def reset(node: str | None = None, by: str = "a reset") -> list[str]:
    """Allow the native engine again, on ``node`` or everywhere; the nodes that were reset.

    The count starts from zero: crashes before a reset are not counted any more.
    """
    store = _store()
    if not store.available():
        return []
    now = utcnow()
    done = [
        a.node_id
        for a in store.alarms(now)
        if a.kind == SWITCHED and not a.ended_at and node in (None, a.node_id)
        if _end_switch(store, a, by, now)
    ]
    watch.forget()
    return done


def _settle(store: Any, runs: list, now: datetime, starting: int | None = None) -> None:
    """End the runs whose process is gone.

    The process is looked for before the row is read: a worker that stops cleanly signs its
    row off first, so a row that is not signed off then belongs to a crash.

    Args:
        starting: PID of the process that is about to become a worker. An earlier run with that
            PID is over. In a container that restarts, that is the only proof there is.
    """

    def is_gone(run: Any) -> bool:
        mine = run.pid == starting and run.node_id == node_id()
        return mine or _process_exists(run) is False

    gone = [r for r in runs if not r.ended_at and is_gone(r)]
    if not gone:
        return
    rows = {store.address_of(w): w for w in store.workers()}
    for run in gone:
        row = rows.get(store.address(run.node_id, run.pid))
        if run.engine == PYTHON or run.told_at:
            ended = STOPPED
        elif row is not None and row.status == "dead" and row.started_at >= run.started_at:
            # Signed off by itself or by a reaper: nobody can tell, so it is no alarm. The
            # host may still be about to say.
            if (now - max(row.last_heartbeat, run.started_at)).total_seconds() < START_SECONDS:
                continue
            ended = UNKNOWN
        else:
            ended = CRASH
        if store.update_run(run.id, only_open=True, ended=ended, ended_at=now):
            run.ended, run.ended_at = ended, now
            if ended == CRASH:
                check_switch(store, run.node_id, now)


# ---------------------------------------------------------------------------
# Looking
# ---------------------------------------------------------------------------


class Watch:
    """One process's memory between two looks. The alarms themselves are in the database."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.forget()

    def forget(self) -> None:
        self._looked_at: datetime | None = None
        self._since: datetime | None = None  # looking without a gap since then
        self._held: dict[Any, datetime] = {}
        self._seen: set = set()
        self._runs_by_address: dict[Any, Any] = {}  # the newest run of each
        self._failures: tuple[datetime, dict] | None = None
        self._payload: tuple[float, dict] | None = None

    def look(self, now: datetime | None = None, only_events: bool = False) -> None:
        """Compare what is with the open alarms; open and end them.

        Args:
            now: The time, for tests.
            only_events: For a witness that looks once, a launcher or a host: open the alarms
                of fallbacks and crashes and leave the others to those who watch.
        """
        store = _store()
        if not store.available():
            return
        now = now or utcnow()
        if (
            self._looked_at is None
            or not 0 <= (now - self._looked_at).total_seconds() <= MAX_GAP_SECONDS
        ):
            self.forget()
            self._since = now
        try:
            self._look(store, now, only_events)
        except BaseException:
            self.forget()  # after an outage every beat looks old: watch anew
            raise
        self._looked_at = now

    def _look(self, store: Any, now: datetime, only_events: bool) -> None:
        since = now - timedelta(hours=max(crash_window_hours(), 24.0))
        runs = store.runs(since, MAX_RUNS)
        alarms = [a for a in store.alarms(since) if not a.ended_at]
        if not runs and not alarms:
            return
        _settle(store, runs, now)
        workers = store.workers()
        rows = {store.address_of(w): w for w in workers}
        newest: dict[Any, Any] = {}
        for run in runs:  # newest first
            newest.setdefault(store.address(run.node_id, run.pid), run)
        self._runs_by_address = newest
        live: list[tuple[Any, Any]] = []  # beating runs with their rows
        wanted: dict[str, tuple[str, str, dict]] = {}
        waiting: set[str] = set()  # neither open nor end these yet

        for run in runs:
            if run.ended_at:
                continue
            address = store.address(run.node_id, run.pid)
            row = rows.get(address)
            if newest[address] is not run:
                # The PID has been given to a later start: a container that was killed.
                self._end(store, run, UNKNOWN if run.engine == PYTHON else CRASH, now)
            elif self._beats(run, row, now):
                live.append((run, row))
            elif run.engine == PYTHON:
                if (now - run.started_at).total_seconds() > 2 * START_SECONDS:
                    self._end(store, run, STOPPED, now)
            else:
                self._silent(store, run, row, workers, now, wanted, waiting)

        self._not_used(runs, live, now, wanted)
        self._crashed(store, runs, live, workers, rows, now, wanted)
        if only_events:
            events = {k: v for k, v in wanted.items() if v[0] in (NOT_USED, CRASHED)}
            self._apply(store, alarms, events, {a.key for a in alarms}, now)
            return
        self._stalled(store, live, now, wanted, waiting)
        self._more_failures(store, runs, live, now, wanted, alarms)
        self._switches(store, alarms, live)
        self._apply(store, alarms, wanted, waiting, now)

    @staticmethod
    def _end(store: Any, run: Any, ended: str, now: datetime) -> None:
        if store.update_run(run.id, only_open=True, ended=ended, ended_at=now):
            run.ended, run.ended_at = ended, now
            if ended in COUNTED:
                check_switch(store, run.node_id, now)

    def _beats(self, run: Any, row: Any, now: datetime) -> bool:
        if row is None or row.last_heartbeat < run.started_at - timedelta(seconds=1):
            return (now - run.started_at).total_seconds() < START_SECONDS
        age = (now - row.last_heartbeat).total_seconds()
        return row.status != "dead" and age < _alive_timeout()

    def _for(self, key: Any, now: datetime) -> float:
        """How long the condition ``key`` has been seen at every look."""
        self._seen.add(key)
        return (now - self._held.setdefault(key, now)).total_seconds()

    def _silent(self, store, run, row, workers, now, wanted, waiting) -> None:
        """A native worker without a fresh heartbeat that is not known to have ended."""
        exists = _process_exists(run)
        if exists is False:
            return  # _settle waits for its host's word
        beat = max(run.started_at, row.last_heartbeat) if row is not None else run.started_at
        quiet = (now - beat).total_seconds()
        key = f"{SILENT}:{worker_name(run)}"
        over = row is not None and row.status == "dead" or self._replaced(store, run, workers, now)
        if exists is None and quiet > CRASH_SETTLED_SECONDS and over:
            self._end(store, run, UNKNOWN, now)
            return
        # After an outage each worker needs up to the longest reconnect pause to beat again.
        # A row that is signed off belongs to a worker that is about to end, or to a hung one.
        watched = (now - self._since).total_seconds()
        settling = (
            row is not None
            and row.status == "dead"
            and (self._for(key, now) < _alive_timeout() or exists is None)
        )
        if settling or watched < _alive_timeout() + _number("DB_RECONNECT_BACKOFF_MAX", 30.0):
            waiting.add(key)
            return
        wanted[key] = (
            SILENT,
            run.node_id,
            {
                "workers": [worker_name(run)],
                "queues": run.queues,
                "since": beat.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                "process": exists,
            },
        )

    def _replaced(self, store: Any, run: Any, workers: list, now: datetime) -> bool:
        """Whether some other worker beats that serves a queue of ``run``."""
        limit = now - timedelta(seconds=_alive_timeout())
        for worker in workers:
            if worker.status == "dead" or worker.last_heartbeat < limit:
                continue
            if store.address_of(worker) == store.address(run.node_id, run.pid):
                if worker.started_at <= run.started_at:
                    continue
            other = self._runs_by_address.get(store.address_of(worker))
            if (
                other is None
                or other.id == run.id
                or set(other.queues or []) & set(run.queues or [])
            ):
                return True
        return False

    @staticmethod
    def _not_used(runs, live, now, wanted) -> None:
        beating = {run.id for run, row in live if row is not None}
        groups: dict[tuple, list] = {}
        for run in runs:
            if run.engine != PYTHON or run.reason == SWITCH_REASON:
                continue
            # A worker that ends at once (--strict, or a crash of the project) has no row.
            starting = (
                now - run.started_at
            ).total_seconds() < 2 * START_SECONDS and run.ended != STOPPED
            if run.id in beating or (starting and not run.ended_at):
                groups.setdefault((run.node_id, run.reason), []).append(run)
        for (node, reason), group in groups.items():
            wanted[f"{NOT_USED}:{node}:{reason}"[:255]] = (
                NOT_USED,
                node,
                {
                    "workers": sorted(worker_name(r) for r in group),
                    "reason": reason,
                },
            )

    def _crashed(self, store, runs, live, workers, rows, now, wanted) -> None:
        alarms = store.alarms(now - timedelta(hours=crash_window_hours()))
        hours = crash_window_hours()
        for node in {r.node_id for r in runs if r.ended in COUNTED}:
            if _switch_of(alarms, node) is not None:
                continue  # that alarm says it all
            reset_at = _last_reset(alarms, node)
            all_of = [
                r
                for r in runs
                if r.node_id == node
                and r.ended in COUNTED
                and (not reset_at or r.ended_at > reset_at)
            ]
            recent = [r for r in all_of if now - r.ended_at < timedelta(hours=hours)]
            if not recent:
                continue
            last = max(recent, key=lambda r: r.ended_at)
            settled = (now - last.ended_at).total_seconds() >= CRASH_SETTLED_SECONDS
            if settled and self._replaced(store, last, workers, now):
                continue
            wanted[f"{CRASHED}:{node}"] = (
                CRASHED,
                node,
                {
                    "workers": [worker_name(last)],
                    "queues": last.queues,
                    "exit": describe_exit(last.exit_code),
                    "hung": last.ended == HUNG,
                    "last_at": last.ended_at.astimezone(timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S UTC"
                    ),
                    "last_hour": sum(now - r.ended_at < timedelta(hours=1) for r in recent),
                    "in_window": len(recent),
                    "window_hours": hours,
                    "limit": crash_limit(),
                },
            )

    def _stalled(self, store, live, now, wanted, waiting) -> None:
        """A due job that nothing holds back, beside a native worker that does nothing.

        Serial jobs of a queue in which a job runs, and jobs with a limited tag, may wait for
        good reasons and are never evidence. Delayed and dependent jobs have no due entry.
        The same job must have waited, and the same worker must have finished nothing, at
        every look for ``STALL_SECONDS``.
        """
        idle: dict[str, list] = {}
        for run, row in live:
            if run.engine != NATIVE or row is None or row.status != "idle":
                continue
            paused = getattr(row, "paused_until", None)
            if paused is None or paused <= now:
                for queue in run.queues or []:
                    idle.setdefault(queue, []).append((run, row))
        if not idle:
            return
        from .claiming import _config_limits
        from .tag_limits import get_tag_concurrency_limits

        limited: set[str] | None = None
        patience = max(STALL_SECONDS, 3 * _number("WORKER_POLL_INTERVAL", 5.0))
        for queue, pairs in idle.items():
            jobs = store.waiting(queue, now, now - timedelta(seconds=patience), 50)
            if not jobs:
                continue
            if limited is None:
                limited = {*get_tag_concurrency_limits(), *_config_limits("TAG_RATE_LIMITS")}
            running = store.is_running(queue)
            free = [j for j in jobs if (j[1] or not running) and not limited & set(j[2])]
            waits = [
                (self._for((STALLED, queue, job[0], run.id, row.jobs_processed), now), run, job)
                for job in free
                for run, row in pairs
            ]
            if not waits:
                continue
            seconds, run, job = max(waits, key=lambda w: w[0])
            key = f"{STALLED}:{queue}"
            if seconds < patience:
                waiting.add(key)
                continue
            wanted[key] = (
                STALLED,
                run.node_id,
                {
                    "workers": sorted({worker_name(r) for r, _ in pairs}),
                    "queue": queue,
                    "job_id": str(job[0]),
                    "seconds": int(patience),
                },
            )

    def _more_failures(self, store, runs, live, now, wanted, alarms) -> None:
        if not any(run.engine == NATIVE for run, _ in live):
            return
        if (
            self._failures is None
            or (now - self._failures[0]).total_seconds() >= FAILURE_CHECK_SECONDS
        ):
            self._failures = (now, _failure_figures(store, runs, now))
        figures = self._failures[1]
        is_open = any(a.kind == FAILURES for a in alarms)
        if figures["clear"] or (is_open and not figures["gone"]):
            shown = ("native_jobs", "native_bad", "other_jobs", "other_bad", "tasks")
            nodes = sorted({run.node_id for run, _ in live if run.engine == NATIVE})
            wanted[f"{FAILURES}:"] = (
                FAILURES,
                ", ".join(nodes)[:255],
                {
                    "workers": sorted(worker_name(r) for r, _ in live if r.engine == NATIVE),
                    **{name: figures[name] for name in shown},
                },
            )

    @staticmethod
    def _switches(store, alarms, live) -> None:
        """Keep the list of workers that still have the native engine current."""
        for alarm in alarms:
            if alarm.kind == SWITCHED:
                left = sorted(
                    worker_name(r)
                    for r, _ in live
                    if r.node_id == alarm.node_id and r.engine == NATIVE
                )
                if left != alarm.details.get("still_native"):
                    store.update_alarm(alarm.id, details={**alarm.details, "still_native": left})

    def _apply(self, store, alarms, wanted, waiting, now) -> None:
        is_open = {a.key: a for a in alarms}
        for key, (kind, _, details) in wanted.items():
            if kind == SILENT and key in is_open:  # a reaper that marks the row touches its beat
                details["since"] = is_open[key].details["since"]
        for key, (kind, node, details) in wanted.items():
            alarm = is_open.get(key)
            if alarm is None:
                _open_alarm(store, kind, key[len(kind) + 1 :], node, details, now)
            elif alarm.details != details:
                if details.get("process", True) is None and alarm.details.get("process"):
                    continue  # somebody nearer knows more
                store.update_alarm(alarm.id, details=details)
        for key, alarm in is_open.items():
            if alarm.kind != SWITCHED and key not in wanted and key not in waiting:
                if store.update_alarm(alarm.id, ended_at=now):
                    logger.info(
                        f"Alarm ended: {describe(alarm.kind, alarm.node_id, alarm.details)[0]}"
                    )
        self._held = {k: v for k, v in self._held.items() if k in self._seen}
        self._seen = set()

    def report(self) -> dict:
        """What both dashboards show, looked up at most every five seconds per process."""
        with self._lock:
            if self._payload is None or time.monotonic() - self._payload[0] > 5:
                self.look()
                self._payload = (time.monotonic(), build_report())
            return self._payload[1]


watch = Watch()


def _failure_figures(store: Any, runs: list, now: datetime) -> dict:
    """The comparison of the last 24 hours, one vote per job and engine; retries have none."""
    native: dict[tuple, list] = {}
    for run in runs:
        if run.engine == NATIVE:
            native.setdefault((run.node_id, run.pid), []).append(run)
    since = now - timedelta(hours=24)
    votes: dict[tuple[int, bool], tuple[int, bool]] = {}
    for job_id, node, pid, claimed_at, outcome in store.attempts(since, FAILURE_ATTEMPTS):
        by_native = any(
            r.started_at <= claimed_at and (r.ended_at is None or claimed_at <= r.ended_at)
            for r in native.get((node, pid), ())
        )
        bucket = int(claimed_at.timestamp() // FAILURE_BUCKET_SECONDS)
        _, bad = votes.get((job_id, by_native), (0, False))
        votes[job_id, by_native] = (bucket, bad or outcome != "success")
    if len({by_native for _, by_native in votes}) < 2:
        return {**compare_failures([]), "tasks": []}
    ids = sorted({job_id for job_id, _ in votes})
    known: dict[int, tuple[str, str]] = {}
    for start in range(0, len(ids), 500):
        known.update(store.first_tries(ids[start : start + 500], since))
    strata: dict[tuple, list[int]] = {}
    for (job_id, by_native), (bucket, bad) in votes.items():
        if job_id in known:
            cell = strata.setdefault((*known[job_id], bucket), [0, 0, 0, 0])
            cell[0 if by_native else 2] += 1
            cell[1 if by_native else 3] += bad
    excess: dict[str, float] = {}
    for (task, _, _), (n1, bad1, n0, bad0) in strata.items():
        if n1 and n0:
            excess[task] = excess.get(task, 0.0) + bad1 - n1 * (bad1 + bad0) / (n1 + n0)
    worst = sorted((t for t in excess if excess[t] > 0), key=lambda t: -excess[t])[:5]
    return {**compare_failures(tuple(c) for c in strata.values()), "tasks": worst}


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def build_report() -> dict:
    """The JSON of both modes."""
    store = _store()
    out: dict = {
        "available": store.available(),
        "generated_at": _iso(utcnow()),
        "crash_limit": crash_limit(),
        "crash_window_hours": crash_window_hours(),
        "workers": [],
        "ended_workers": [],
        "alarms": [],
        "recent": [],
    }
    if not out["available"]:
        return out
    since = utcnow() - timedelta(hours=24)
    rows = {store.address_of(w): w for w in store.workers()}
    seen = set()
    for run in store.runs(since, MAX_RUNS):
        address = store.address(run.node_id, run.pid)
        row = rows.get(address)
        if row is None or address in seen:
            continue
        if run.ended_at and row.status != "dead" and row.last_heartbeat > run.ended_at:
            continue  # it beats: another process has the PID now
        seen.add(address)
        # A crashed worker's row stays in the worker lists: they must not call it Python.
        out["ended_workers" if run.ended_at else "workers"].append(
            {
                "id": str(row.id),
                "name": worker_name(run),
                "node": run.node_id,
                "pid": run.pid,
                "queues": run.queues,
                "engine": run.engine,
                "version": run.version if run.engine == NATIVE else "",
                "reason": run.reason,
                "status": row.status,
                "started_at": _iso(run.started_at),
                "last_heartbeat": _iso(row.last_heartbeat),
            }
        )
    for alarm in store.alarms(since):
        title, what, to_do = describe(alarm.kind, alarm.node_id, alarm.details)
        out["recent" if alarm.ended_at else "alarms"].append(
            {
                "id": alarm.id,
                "kind": alarm.kind,
                "node": alarm.node_id,
                "workers": alarm.details.get("workers", []),
                "started_at": _iso(alarm.started_at),
                "ended_at": _iso(alarm.ended_at),
                "title": title,
                "message": what,
                "advice": to_do,
                "can_reset": alarm.kind == SWITCHED and not alarm.ended_at,
                "details": alarm.details,
            }
        )
    return out


def status_lines() -> list[str]:
    """The report as plain text, for the commands of both modes."""
    report = watch.report()
    if not report["available"]:
        return ["The tables of the native engine's alarms are missing: run sqlery's migrations."]
    lines = []
    for worker in report["workers"]:
        about = worker["version"] if worker["engine"] == NATIVE else worker["reason"]
        lines.append(f"{worker['name']}: {worker['engine']} ({about}), {worker['status']}")
    for alarm in report["alarms"]:
        lines.append(f"ALARM since {alarm['started_at']}: {alarm['title']}. {alarm['message']}")
        lines.append(f"  What to do: {alarm['advice']}")
    for alarm in report["recent"]:
        times = f"{alarm['started_at']} to {alarm['ended_at']}"
        lines.append(f"Ended, {times}: {alarm['title']}. {alarm['message']}")
    return lines or ["No worker has been asked to use the native engine, and there is no alarm."]


# ---------------------------------------------------------------------------
# The daemon
# ---------------------------------------------------------------------------


def daemon_cycle(pool: Any) -> None:
    """One look per daemon cycle, then one step of replacing workers. Never raises."""
    from ..native.launch import engine_name

    try:
        if engine_name() != NATIVE:
            return
        pool.reap_children()  # its exit statuses first
        watch.look()
        replace_workers(pool)
    except Exception as e:
        logger.error(
            f"Watching the native engine failed: {type(e).__name__}: {without_secrets(str(e))}"
        )


def _on_wrong_engine(run: Any, switched: bool) -> bool:
    if run.ended_at or run.told_at:
        return False
    if switched:
        return run.engine == NATIVE
    return run.engine == PYTHON and run.reason == SWITCH_REASON


def replace_workers(pool: Any, seconds: float = REPLACE_SECONDS) -> int:
    """Stop workers of this pool that the switch, or its reset, wants on the other engine.

    SIGTERM ends a running job at once, so a worker only gets it between two jobs, with claims
    held back (``if_idle``). In Django mode a busy worker is paused first, one after the other;
    a standalone worker has no pause and is caught when its queue is empty for a moment. The
    pool starts the replacements. Workers that no pool started are left alone, because nobody
    promises to start them again; the alarm names them.
    """
    store, node = _store(), node_id()
    if not store.available():
        return 0
    now = utcnow()
    switched = _switch_of(store.alarms(now), node) is not None
    started = pool.started_pids()
    runs = [
        r
        for r in store.runs(now, MAX_RUNS)
        if r.node_id == node and r.pid in started and _on_wrong_engine(r, switched)
    ]
    if not runs:
        return 0
    stopped, end = 0, time.monotonic() + seconds
    while runs:
        rows = {store.address_of(w): w for w in store.workers()}
        if store.can_pause:
            _pause_next(store, runs, rows)
        for run in list(runs):
            row = rows.get(store.address(run.node_id, run.pid))
            if row is None or row.status != "idle":
                continue

            def stop(pid: int = run.pid) -> None:
                os.kill(pid, signal.SIGTERM)

            try:
                if not _process_exists(run) or not store.if_idle(row, stop):
                    continue
            except Exception as e:  # a lock not to be had in time: next round
                logger.debug(f"{worker_name(run)} is not replaced yet: {type(e).__name__}")
                continue
            store.tell(node, [run.pid], utcnow())
            logger.info(f"{worker_name(run)} is replaced: it runs the {run.engine} engine")
            runs.remove(run)
            stopped += 1
        if time.monotonic() >= end:
            break
        time.sleep(0.05)
    return stopped


def _pause_next(store: Any, runs: list, rows: dict) -> None:
    """Renew the pauses given, and give another once every paused worker is still at work."""
    now = utcnow()
    mine = [rows[a] for r in runs if (a := store.address(r.node_id, r.pid)) in rows]
    paused = [w for w in mine if w.paused_until and w.paused_until > now]
    for worker in paused:
        store.pause(worker, now)
    if all(w.status == "busy" for w in paused):
        for worker in mine:
            if worker not in paused:
                store.pause(worker, now)
                return
