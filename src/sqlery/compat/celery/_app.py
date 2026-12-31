"""``Celery``: the app object, and the current app that ``shared_task`` uses."""

from __future__ import annotations

import fnmatch
import importlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Self
from zoneinfo import ZoneInfo

from sqlery.compat.noop import caller, unsupported, warn_noop
from sqlery.core.checkpoint import _current_job

from . import _task
from ._conf import Settings, load_object
from ._control import Control
from ._task import Proxy, Task, make_task, register_instance, registry
from .canvas import Signature, signature
from .exceptions import NotRegistered, QueueNotFound
from .result import AsyncResult, GroupResult, ResultSet

logger = logging.getLogger(__name__)

_current: Celery | None = None

_WORKER = "Start a worker with `sqlery-worker --queues ...` or `python manage.py daemon start`."
_BROKER = "sqlery has no broker connection: the database is the queue."
_ATTRIBUTES = {
    "Beat": "The scheduler runs in sqlery's worker or daemon.",
    "WorkController": _WORKER,
    "Worker": _WORKER,
    "amqp": _BROKER,
    "backend": "Use AsyncResult, or sqlery.compat.get_backend().",
    "broker_connection": _BROKER,
    "bugreport": "Use sqlery's dashboard.",
    "connection": _BROKER,
    "connection_for_read": _BROKER,
    "connection_for_write": _BROKER,
    "connection_or_acquire": _BROKER,
    "events": "Read the jobs from sqlery's dashboard or the job tables.",
    "log": "Use the logging module.",
    "pool": _BROKER,
    "producer_or_acquire": _BROKER,
    "producer_pool": _BROKER,
    "select_queues": _WORKER,
    "setup_security": "See docs/SECURITY.md.",
    "steps": _WORKER,
}


def get_current_app() -> Celery:
    """The app created last, or a default one."""
    return _current or Celery("default")


class _AppSignal:
    """``app.on_after_configure``: its handlers run in ``app.sync_beat_schedule()``."""

    def __init__(self, name: str):
        self.name = name
        self.receivers: list[Callable] = []
        self.place: tuple[str, int] | None = None  # where the first handler was connected

    def connect(self, receiver: Callable | None = None, *args: Any, **kwargs: Any) -> Callable:
        if receiver is None:
            return self.connect
        self.place = self.place or caller()
        self.receivers.append(receiver)
        return receiver


class Celery:
    """Drop-in for ``celery.Celery``. ``broker`` and ``backend`` are accepted and ignored."""

    AsyncResult = AsyncResult
    GroupResult = GroupResult
    ResultSet = ResultSet

    def __init__(
        self,
        main: str | None = None,
        loader: Any = None,
        backend: Any = None,
        amqp: Any = None,
        events: Any = None,
        log: Any = None,
        control: Any = None,
        set_as_current: bool = True,
        tasks: Any = None,
        broker: Any = None,
        include: Iterable[str] | None = None,
        changes: dict | None = None,
        config_source: Any = None,
        fixups: Any = None,
        task_cls: Any = None,
        autofinalize: bool = True,
        namespace: str | None = None,
        strict_typing: bool = True,
        **kwargs: Any,
    ):
        self.main = main
        self.strict_typing = strict_typing
        self.Task = load_object(task_cls) if task_cls else Task
        self.on_after_configure = _AppSignal("on_after_configure")
        self.on_after_finalize = _AppSignal("on_after_finalize")
        self.control = Control(self)
        self._conf = Settings()
        self._sources: list[tuple[Any, str | None, tuple[str, int]]] = []
        self._autodiscover: list[tuple[Any, str | None]] = []
        self._hooks_ran = False
        self._beat_checked = False
        for name, value in (("broker_url", broker), ("result_backend", backend)):
            if value is not None:
                self._conf[name] = value
        for name, value in (
            ("loader", loader),
            ("amqp", amqp),
            ("events", events),
            ("log", log),
            ("control", control),
            ("fixups", fixups),
        ):
            if value is not None:
                warn_noop(f"Celery({name}=)", "sqlery has no such component.")
        if include:
            self._conf["include"] = tuple(include)
        if config_source:
            self.config_from_object(config_source, namespace=namespace)
        self._conf.update(changes or {})
        if set_as_current:
            self.set_current()

    # --- configuration -----------------------------------------------------

    @property
    def conf(self) -> Settings:
        """The settings. ``config_from_object`` is read here, on first use, as in Celery."""
        while self._sources:
            source, namespace, place = self._sources[0]
            self._conf.load(source, namespace, place)
            self._sources.pop(0)
        return self._conf

    def config_from_object(
        self, obj: Any, silent: bool = False, force: bool = False, namespace: str | None = None
    ) -> None:
        """Read settings from an object, a module or its name, later (or now with ``force``)."""
        self._sources.append((obj, namespace, caller()))
        if force:
            _ = self.conf

    def config_from_envvar(self, variable_name: str, silent: bool = False, force: bool = False):
        """Read settings from the module that an environment variable names."""
        import os

        self.config_from_object(os.environ[variable_name], force=force)

    def add_defaults(self, fun: Any) -> None:
        """Set the given settings where nothing else has."""
        for name, value in (fun() if callable(fun) else fun).items():
            if name not in self.conf._values:
                self.conf[name] = value

    @property
    def timezone(self) -> Any:
        """The ``timezone`` setting as a ``tzinfo``; UTC if there is none."""
        name = self.conf.timezone
        if name:
            return ZoneInfo(name) if isinstance(name, str) else name
        return UTC if self.conf.enable_utc else datetime.now().astimezone().tzinfo

    def now(self) -> datetime:
        """The current time in the app's time zone."""
        return datetime.now(self.timezone)

    def set_current(self) -> None:
        """Make this the app that ``shared_task`` and ``current_app`` use."""
        global _current
        _current = self

    set_default = set_current

    def finalize(self, auto: bool = False) -> None:
        """Nothing to do: tasks are ready when they are defined."""

    def close(self) -> None:
        """Nothing to do: the app holds no connection."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # --- tasks -------------------------------------------------------------

    @property
    def tasks(self) -> dict[str, Task]:
        """Every task by name. All apps share it."""
        self._import_task_modules()
        return registry

    @property
    def current_task(self) -> Task | None:
        return _task.get_current_task()

    current_worker_task = current_task

    def gen_task_name(self, name: str, module: str) -> str:
        """The name of a task that has none of its own: ``module.function``."""
        return f"{self.main if module == '__main__' and self.main else module}.{name}"

    def task(self, *args: Any, **opts: Any) -> Any:
        """Decorator that makes a task: ``@app.task`` or ``@app.task(bind=True, ...)``."""

        def decorate(fun: Callable) -> Task:
            options = dict(opts)
            options.pop("lazy", None)
            options.pop("shared", None)
            name = options.pop("name", None) or self.gen_task_name(fun.__name__, fun.__module__)
            base = options.pop("base", None) or self.Task
            return make_task(self, fun, base, name, options)

        if len(args) == 1 and callable(args[0]) and not opts:
            return decorate(args[0])
        if args:
            raise TypeError("@app.task() takes keyword arguments only")
        return decorate

    def register_task(self, task: Any, **options: Any) -> Task:
        """Register a class-based task (a ``Task`` subclass or an instance)."""
        return register_instance(self, task, **options)

    def autodiscover_tasks(
        self, packages: Any = None, related_name: str | None = "tasks", force: bool = False
    ) -> None:
        """Import ``<package>.<related_name>`` of each package when a task is looked up by name.

        In Django the packages default to the installed apps. sqlery's workers import a job's
        module by its path, and preload each app's ``tasks`` module.
        """
        self._autodiscover.append((packages, related_name))
        if force:
            self._import_task_modules()

    def _import_task_modules(self) -> None:
        """Import what ``include``, ``imports`` and ``autodiscover_tasks`` name, once."""
        pending, self._autodiscover = self._autodiscover, []
        for name in (*self.conf.include, *self.conf.imports):
            importlib.import_module(name)
        for packages, related_name in pending:
            packages = packages() if callable(packages) else packages
            if packages is None:
                from django.apps import apps

                packages = [config.name for config in apps.get_app_configs()]
            for package in packages:
                name = f"{package}.{related_name}" if related_name else package
                try:
                    importlib.import_module(name)
                except ModuleNotFoundError as exc:
                    if exc.name != name:  # a missing import inside the module is a real error
                        raise

    def _find_task(self, name: Any) -> Any:
        """The task called ``name``, or its path if it may exist in the worker only."""
        if not isinstance(name, str):
            return name
        if name not in registry:
            self._import_task_modules()
        if name in registry:
            return registry[name]
        module, _, attribute = name.rpartition(".")
        if not module:
            raise NotRegistered(name)
        try:
            found = getattr(importlib.import_module(module), attribute, None)
        except ModuleNotFoundError:
            return name  # another code base's task: the worker has to be able to import it
        if found is None:
            raise NotRegistered(name)
        return found if isinstance(found, Task) else name

    def send_task(
        self, name: str, args: Any = None, kwargs: dict | None = None, **options: Any
    ) -> AsyncResult:
        """Enqueue a task by name. ``task_always_eager`` does not apply, as in Celery."""
        options.pop("task_type", None)
        task = self._find_task(name)
        return _task.enqueue(task, tuple(args or ()), dict(kwargs or {}), options)

    def signature(self, *args: Any, **kwargs: Any) -> Any:
        """``signature()`` for this app."""
        return signature(*args, **kwargs)

    # --- routing -----------------------------------------------------------

    def _route(self, name: str, args: tuple, kwargs: dict, options: dict, task: Any) -> dict:
        """``options`` with the ``queue`` that they, ``task_routes`` or the default queue give.

        Explicit options win over the route, as in Celery. A routing key is looked up in
        ``task_queues``; one that leads to no queue is refused, since the job would end up in the
        wrong place.
        """
        given = {k: v for k, v in options.items() if v is not None}
        merged = {**(self._lookup_route(name, args, kwargs, given, task) or {}), **given}
        if merged.get("queue") is None:
            merged["queue"] = self._queue_by_routing_key(merged)
            if merged["queue"] is None:
                merged["queue"] = self.conf.task_default_queue
            else:  # the key did its work
                merged.pop("routing_key", None)
                merged.pop("exchange", None)
        return merged

    def _lookup_route(self, name, args, kwargs, options, task) -> dict | None:
        routes = self.conf.task_routes
        if not routes:
            return None
        for router in routes if isinstance(routes, (list, tuple)) else (routes,):
            if isinstance(router, str):
                router = load_object(router)
            if isinstance(router, (Mapping, list, tuple)):
                route = _match(dict(router), name)
            else:
                route = router(name, args, kwargs, options, task=task)
            if route is not None:
                return {"queue": route} if isinstance(route, str) else dict(route)
        return None

    def _queue_by_routing_key(self, options: dict) -> str | None:
        key = options.get("routing_key")
        if key is None and options.get("exchange") is None:
            return None
        queues = self.conf.task_queues or ()
        if isinstance(queues, Mapping):
            pairs = [(queue, (value or {}).get("routing_key")) for queue, value in queues.items()]
        else:
            pairs = [(q.name, getattr(q, "routing_key", None)) for q in queues]
        for queue, routing_key in pairs:
            if key is not None and key in (routing_key, queue):
                return queue
        raise QueueNotFound(
            f"sqlery has no exchanges, and no queue in task_queues has the routing key {key!r}. "
            "Use queue= to choose the queue."
        )

    # --- periodic tasks ----------------------------------------------------

    def add_periodic_task(
        self,
        schedule: Any,
        sig: Any,
        args: Any = (),
        kwargs: Any = (),
        name: str | None = None,
        **opts: Any,
    ) -> str:
        """Add an entry to ``beat_schedule``; returns its name. See ``sync_beat_schedule``."""
        sig = (
            sig.clone(args, dict(kwargs))
            if isinstance(sig, Signature)
            else signature(sig, args, dict(kwargs))
        )
        options = {k: v for k, v in {**sig.options, **opts}.items() if v not in (None, [])}
        key = name or repr(sig)
        self.conf.beat_schedule[key] = {
            "schedule": schedule,
            "task": sig.task,
            "args": sig.args,
            "kwargs": sig.kwargs,
            "options": options,
        }
        return key

    def _run_configure_hooks(self) -> None:
        if not self._hooks_ran:
            self._hooks_ran = True
            for hook in (self.on_after_configure, self.on_after_finalize):
                for receiver in hook.receivers:
                    receiver(self)

    def _check_beat(self) -> str | None:
        """Warn, once per process, if the database does not have this app's beat schedule;
        returns the problem."""
        if self._beat_checked:
            return None
        self._beat_checked = True  # first: the handlers that are run may enqueue
        from ._beat import not_synced

        problem = not_synced(self)
        if problem:
            place = self.conf.beat_place or self.on_after_configure.place
            warn_noop("beat_schedule by itself", problem, place or self.on_after_finalize.place)
        return problem

    def _check_beat_on_enqueue(self) -> None:
        """The check on the first enqueue of a process. Not in a job: its worker has its own."""
        if _current_job.get() is None:
            self._check_beat()

    def sync_beat_schedule(self) -> list[str]:
        """Not in Celery: write ``beat_schedule`` to sqlery's ``ScheduledTask`` table.

        Call it at each deploy, after the migrations. Returns the entry names.
        """
        from ._beat import sync_beat_schedule

        names = sync_beat_schedule(self)
        self._beat_checked = True
        return names

    # --- not supported -----------------------------------------------------

    def start(self, argv: Any = None) -> None:
        raise unsupported("app.start()", _WORKER)

    def worker_main(self, argv: Any = None) -> None:
        raise unsupported("app.worker_main()", _WORKER)

    def __getattr__(self, name: str) -> Any:
        if name in _ATTRIBUTES:
            raise unsupported(f"app.{name}", _ATTRIBUTES[name])
        raise AttributeError(f"'Celery' object has no attribute {name!r}")

    def __repr__(self) -> str:
        return f"<Celery {self.main or '__main__'}>"


def _match(routes: dict, name: str) -> Any:
    """The route for ``name`` in a ``task_routes`` mapping: exact, then patterns in order."""
    if name in routes:
        return routes[name]
    for pattern, route in routes.items():
        if isinstance(pattern, re.Pattern):
            if pattern.match(name):
                return route
        elif "*" in pattern and fnmatch.fnmatchcase(name, pattern):
            return route
    return None


def shared_task(*args: Any, **kwargs: Any) -> Any:
    """``@shared_task``: a task of the current app, whichever that is when the task runs."""

    def decorate(fun: Callable) -> Task:
        task = get_current_app().task(**kwargs)(fun)
        task._app = None
        return task

    if len(args) == 1 and callable(args[0]) and not kwargs:
        return decorate(args[0])
    return decorate


def scheduler_problem() -> str | None:
    """For sqlery's scheduler, which also logs it: see :meth:`Celery._check_beat`."""
    return _current._check_beat() if _current is not None else None


current_app = Proxy(get_current_app, "current_app")

__all__ = ["Celery", "current_app", "get_current_app", "shared_task"]
