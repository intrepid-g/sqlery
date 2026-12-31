"""``app.conf``: Celery's settings, of which sqlery reads the ones in :data:`DEFAULTS`."""

from __future__ import annotations

import importlib
from collections.abc import Mapping, MutableMapping
from typing import Any, Iterator

from sqlery.compat.noop import warn_noop

# Settings that work, and their values when not set. ``None`` leaves it to sqlery's own setting.
DEFAULTS: dict[str, Any] = {
    "beat_schedule": {},
    "enable_utc": True,
    "imports": (),
    "include": (),
    "task_acks_late": None,
    "task_always_eager": False,
    "task_default_priority": None,
    "task_default_queue": None,
    "task_eager_propagates": False,
    "task_queues": None,
    "task_reject_on_worker_lost": None,
    "task_routes": None,
    "task_soft_time_limit": None,
    "task_time_limit": None,
    "timezone": None,
}

# Values that ask for what sqlery does anyway: no warning.
_ALREADY_SO: dict[str, tuple] = {
    "accept_content": (["json"], ("json",), {"json"}, ["application/json"]),
    "result_accept_content": (["json"], ("json",), {"json"}),
    "result_serializer": ("json",),
    "event_serializer": ("json",),
    "task_serializer": ("json",),
    "task_track_started": (True,),
    "task_create_missing_queues": (True,),
    "task_store_errors_even_if_ignored": (True,),
}

_DATABASE = "sqlery keeps the queue in the database it is configured with."
_RESULTS = "Results are kept in the job row."
_INSTEAD = {
    "beat_scheduler": "The scheduler runs in sqlery's worker or daemon.",
    "broker_url": _DATABASE,
    "result_backend": _RESULTS,
    "result_expires": "Use sqlery's JOB_RETENTION setting.",
    "task_annotations": "Set the options on the task.",
    "task_default_rate_limit": "Use sqlery's TAG_RATE_LIMITS setting.",
    "task_ignore_result": "Results are always stored, and deleted by JOB_RETENTION.",
    "worker_concurrency": "Use sqlery's MAX_WORKERS_PER_NODE setting, or --concurrency.",
    "worker_max_memory_per_child": "Use sqlery's setting WORKER_MAX_MEMORY_PER_CHILD.",
    "worker_max_tasks_per_child": "Use sqlery's setting WORKER_MAX_TASKS_PER_CHILD.",
    "worker_pool": "Use sqlery's WORKER_POOL setting.",
    "worker_prefetch_multiplier": "A sqlery worker claims one job at a time.",
}
_INSTEAD_BY_PREFIX = {
    "accept_": "Arguments and results are always stored as JSON.",
    "beat_": "The scheduler runs in sqlery's worker or daemon.",
    "broker_": _DATABASE,
    "cache_": _RESULTS,
    "control_": "sqlery has no remote control; see app.control.",
    "database_": _RESULTS,
    "elasticsearch_": _RESULTS,
    "event_": "The dashboard reads the job rows; there are no events.",
    "mongodb_": _RESULTS,
    "redis_": _RESULTS,
    "result_": _RESULTS,
    "security_": "See docs/SECURITY.md.",
    "task_": "See docs/CELERY_PARITY.md for the task options that work.",
    "worker_": "Configure the worker with sqlery's own settings (docs/CONFIGURATION.md).",
}
BEAT_HINT = (
    "Its entries are written to the database only when you call app.sync_beat_schedule(): "
    "do it at each deploy, or they never run."
)

# Names from before Celery 4, for the settings that work.
_OLD_NAMES = {
    "broker_url": "broker_url",
    "celery_acks_late": "task_acks_late",
    "celery_always_eager": "task_always_eager",
    "celery_default_priority": "task_default_priority",
    "celery_default_queue": "task_default_queue",
    "celery_eager_propagates_exceptions": "task_eager_propagates",
    "celery_enable_utc": "enable_utc",
    "celery_imports": "imports",
    "celery_include": "include",
    "celery_queues": "task_queues",
    "celery_reject_on_worker_lost": "task_reject_on_worker_lost",
    "celery_result_backend": "result_backend",
    "celery_routes": "task_routes",
    "celery_task_serializer": "task_serializer",
    "celery_result_serializer": "result_serializer",
    "celery_accept_content": "accept_content",
    "celery_timezone": "timezone",
    "celerybeat_schedule": "beat_schedule",
    "celeryd_task_soft_time_limit": "task_soft_time_limit",
    "celeryd_task_time_limit": "task_time_limit",
}


def _is_celery_setting(name: str) -> bool:
    return name in DEFAULTS or name.startswith(tuple(_INSTEAD_BY_PREFIX))


def load_object(source: Any) -> Any:
    """``"django.conf:settings"``, ``"proj.celeryconfig"`` or an object, as the object."""
    if not isinstance(source, str):
        return source
    module, colon, attribute = source.partition(":")
    if colon:
        return getattr(importlib.import_module(module), attribute)
    try:
        return importlib.import_module(source)
    except ModuleNotFoundError as exc:
        if exc.name != source or "." not in source:
            raise
        module, _, attribute = source.rpartition(".")
        return getattr(importlib.import_module(module), attribute)


class Settings(MutableMapping):
    """Settings by attribute, item or ``update()``. One that sqlery does not have warns."""

    def __init__(self) -> None:
        object.__setattr__(self, "_values", {})

    def __setitem__(self, name: str, value: Any) -> None:
        self.assign(name, value)

    def assign(self, name: str, value: Any, place: tuple[str, int] | None = None) -> None:
        """Set ``name``; ``place`` is the line a warning points to."""
        name = _OLD_NAMES.get(name.lower(), name)
        self._values[name] = value
        if name == "beat_schedule" and value:
            warn_noop("Setting beat_schedule by itself", BEAT_HINT, place)
        elif name in DEFAULTS or value is None or value in _ALREADY_SO.get(name, ()):
            pass
        elif _is_celery_setting(name):
            prefix = next((p for p in _INSTEAD_BY_PREFIX if name.startswith(p)), "task_")
            warn_noop(name, _INSTEAD.get(name) or _INSTEAD_BY_PREFIX[prefix], place)

    def load(self, source: Any, namespace: str | None, place: tuple[str, int]) -> None:
        """Read the settings of an object, module or mapping (``config_from_object``)."""
        source = load_object(source)
        if isinstance(source, Mapping):
            items = dict(source)
        else:
            items = {name: getattr(source, name) for name in dir(source) if name[0] != "_"}
        prefix = f"{namespace}_" if namespace else ""
        for name, value in items.items():
            if namespace:
                if not name.startswith(prefix):
                    continue
                name = name[len(prefix):].lower()
            else:
                name = _OLD_NAMES.get(name.lower(), name)
                if name != name.lower():
                    continue  # another library's setting, in a shared settings module
            if _is_celery_setting(name):
                self.assign(name, value, place)

    def __getitem__(self, name: str) -> Any:
        if name in self._values:
            return self._values[name]
        if name == "beat_schedule":  # app.conf.beat_schedule["x"] = {...} must be kept
            return self._values.setdefault(name, {})
        return DEFAULTS[name]

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"The Celery setting {name!r} is not set") from None

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __delitem__(self, name: str) -> None:
        del self._values[name]

    def __iter__(self) -> Iterator[str]:
        return iter({**DEFAULTS, **self._values})

    def __len__(self) -> int:
        return len({**DEFAULTS, **self._values})

    def __repr__(self) -> str:
        return f"Settings({self._values!r})"
