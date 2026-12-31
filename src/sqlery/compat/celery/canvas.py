"""Celery-compatible ``celery.canvas``: ``signature``, ``chain``, ``group``, ``chord``.

The jobs are created and linked like those of :mod:`sqlery.core.canvas` (dependencies plus
``pass_result``); this module adds Celery's calling conventions: partial arguments, options,
nesting and eager mode. All jobs of a workflow are created when it is started.
"""

from __future__ import annotations

from typing import Any

from sqlery.compat.noop import unsupported
from sqlery.core import canvas as core

from ._task import Task, enqueue
from .result import GroupResult


def maybe_list(value: Any) -> list:
    """``None`` as an empty list, one value as a list of it."""
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _ids(result: Any) -> list[int]:
    if isinstance(result, GroupResult):
        return [job_id for member in result for job_id in _ids(member)]
    return [result.id]


class _Step:
    """What a signature and the three workflows share."""

    options: dict

    def __or__(self, other: Any) -> chain:
        if not isinstance(other, _Step):
            return NotImplemented
        return chain(self, other)

    def delay(self, *args: Any, **kwargs: Any) -> Any:
        """``apply_async(args, kwargs)``."""
        return self.apply_async(args, kwargs)

    def apply_async(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> Any:
        """Start it. ``args`` go before the arguments it already has."""
        step = self.clone(args, kwargs, **options)
        if _app().conf.task_always_eager:
            return step.apply()
        return step._enqueue()

    def set(self, immutable: bool | None = None, **options: Any) -> Any:
        """Set options (``queue``, ``countdown``, ...) in place; returns ``self``."""
        if immutable is not None:
            self.set_immutable(immutable)
        self.options.update(options)
        return self

    def link(self, callback: Any) -> Any:
        """Run ``callback`` with the result when this succeeds; returns ``callback``."""
        links = self.options.setdefault("link", [])
        if callback not in links:
            links.append(callback)
        return callback

    def link_error(self, errback: Any) -> Any:
        raise unsupported(
            "link_error/on_error", "Use on_failure on the task class, or the task_failure signal."
        )

    on_error = link_error


def _app() -> Any:
    from ._app import get_current_app

    return get_current_app()


class Signature(_Step, core.Signature):
    """A task with arguments and options, not started yet. ``task`` is its name."""

    def __init__(
        self,
        task: Any = None,
        args: Any = None,
        kwargs: dict | None = None,
        options: dict | None = None,
        type: Any = None,
        subtask_type: str | None = None,
        immutable: bool = False,
        app: Any = None,
        **ex: Any,
    ):
        self._type = task if isinstance(task, Task) else type
        super().__init__(
            getattr(task, "name", task),
            tuple(args or ()),
            kwargs,
            {**(options or {}), **ex},
            immutable,
        )

    @property
    def type(self) -> Any:
        """The task object, or its dotted path if it cannot be imported here."""
        if self._type is None:
            self._type = _app()._find_task(self.task)
        return self._type

    @property
    def name(self) -> str:
        return self.task

    @property
    def id(self) -> None:
        return None  # an id exists once the job does

    def set_immutable(self, immutable: bool) -> None:
        self.immutable = immutable

    def clone(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> Signature:
        """A copy, with ``args`` before and ``kwargs`` over its own (unless immutable)."""
        options = {k: v for k, v in options.items() if v is not None}
        if self.immutable:
            args = kwargs = None
        copy = Signature(
            self.task,
            (*(args or ()), *self.args),
            {**self.kwargs, **(kwargs or {})},
            {**self.options, **options},
            immutable=self.immutable,
        )
        copy.options["link"] = maybe_list(copy.options.get("link"))
        copy._type = self._type
        return copy

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the task in this process, as Celery does."""
        step = self.clone(args, kwargs)
        return step.type(*step.args, **step.kwargs)

    def apply(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> Any:
        step = self.clone(args, kwargs, **options)
        return step.type.apply(step.args, step.kwargs, link=step.options["link"])

    def _enqueue(self, depends_on: Any = None, pass_result: str | None = None) -> Any:
        return enqueue(
            self.type,
            self.args,
            self.kwargs,
            dict(self.options),
            depends_on,
            None if self.immutable else pass_result,
        )

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Signature) and (
            (self.task, self.args, self.kwargs, self.options, self.immutable)
            == (other.task, other.args, other.kwargs, other.options, other.immutable)
        )

    __hash__ = object.__hash__

    def __repr__(self) -> str:
        args = [repr(a) for a in self.args] + [f"{k}={v!r}" for k, v in self.kwargs.items()]
        return f"{self.task}({', '.join(args)})"


class group(_Step, core.group):
    """Tasks that run at the same time: ``group(a.s(), b.s())`` or ``group(iterable)``."""

    def __init__(self, *tasks: Any, app: Any = None, **options: Any):
        if len(tasks) == 1:
            only = tasks[0]
            tasks = (
                only.tasks
                if isinstance(only, group)
                else ([only] if isinstance(only, _Step) else only)
            )
        self.tasks: list[Any] = []
        for task in tasks:  # a group in a group is one group, as in Celery
            self.tasks.extend(task.tasks if isinstance(task, group) else [maybe_signature(task)])
        self.options = options

    def set_immutable(self, immutable: bool) -> None:
        for task in self.tasks:
            task.set_immutable(immutable)

    def link(self, callback: Any) -> Any:
        raise TypeError("Cannot add link to group: use a chord")

    def clone(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> group:
        merged = {**self.options, **options}
        if merged.get("link") or merged.get("link_error"):
            raise TypeError("Cannot add link to group: use a chord")
        return group([task.clone(args, kwargs, **merged) for task in self.tasks])

    def __call__(self, *args: Any, **options: Any) -> GroupResult:
        return self.apply_async(args, **options)

    def apply(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> GroupResult:
        return GroupResult(results=[t.apply() for t in self.clone(args, kwargs, **options).tasks])

    def _enqueue(self, depends_on: Any = None, pass_result: str | None = None) -> GroupResult:
        return GroupResult(results=[t._enqueue(depends_on, pass_result) for t in self.tasks])

    def __len__(self) -> int:
        return len(self.tasks)

    def __repr__(self) -> str:
        return f"group({self.tasks!r})"


class chain(_Step, core.chain):
    """Tasks one after the other, each with the result of the one before it.

    A group followed by another task is a chord, and a group of one task is that task.
    """

    def __init__(self, *tasks: Any, app: Any = None, **options: Any):
        if len(tasks) == 1 and not isinstance(tasks[0], _Step):
            tasks = tuple(tasks[0])
        steps: list[Any] = []
        for task in tasks:
            if isinstance(task, group) and len(task) == 1:
                task = task.tasks[0]
            steps.extend(task.clone().steps if isinstance(task, chain) else [maybe_signature(task)])
        if not steps:
            raise ValueError("chain needs at least one task")
        self.steps = steps
        self.options = options

    @property
    def tasks(self) -> list:
        return self.steps

    def set_immutable(self, immutable: bool) -> None:
        self.steps[0].set_immutable(immutable)

    def link(self, callback: Any) -> Any:
        return self.steps[-1].link(callback)

    def clone(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> chain:
        """A copy; arguments and options go to the first task, ``link`` to the last."""
        merged = {**self.options, **options}
        links = maybe_list(merged.pop("link", None))
        steps = [self.steps[0].clone(args, kwargs, **merged)]
        steps += [step.clone() for step in self.steps[1:]]
        for callback in links:
            steps[-1].link(callback)
        return chain(*steps)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.apply_async(args, kwargs)

    def apply(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> Any:
        last = None
        for step in self.clone(args, kwargs, **options).steps:
            result = step.apply(() if last is None else (last.get(),))
            result.parent = last
            last = result
        return last

    def _enqueue(self, depends_on: Any = None, pass_result: str | None = None) -> Any:
        last = None
        for step in self.steps:
            result = step._enqueue(depends_on, pass_result)
            if last is not None:
                result.parent = last
            last, depends_on = result, _ids(result)
            pass_result = "list" if isinstance(result, GroupResult) else "single"
        return last

    def __repr__(self) -> str:
        return " | ".join(repr(step) for step in self.steps)


class chord(_Step, core.chord):
    """A group, then ``body`` with the list of its results: ``chord(header)(body)``."""

    def __init__(self, header: Any, body: Any = None, app: Any = None, **options: Any):
        self.header = (
            header
            if isinstance(header, group)
            else group([header] if isinstance(header, _Step) else header)
        )
        self.body = None if body is None else maybe_signature(body)
        self.options = options

    @property
    def tasks(self) -> list:
        return self.header.tasks

    def set_immutable(self, immutable: bool) -> None:
        self.header.set_immutable(immutable)

    def link(self, callback: Any) -> Any:
        return self.body.link(callback)

    def clone(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> chord:
        """A copy; arguments go to the header and options to the body."""
        kwargs = dict(kwargs or {})
        body = kwargs.pop("body", None) or self.body
        if body is None:
            raise TypeError("chord() missing its body")
        return chord(
            self.header.clone(args, kwargs),
            maybe_signature(body).clone(**{**self.options, **options}),
        )

    def __call__(self, body: Any = None, **options: Any) -> Any:
        return self.apply_async((), {"body": body} if body else {}, **options)

    def apply(self, args: Any = None, kwargs: dict | None = None, **options: Any) -> Any:
        step = self.clone(args, kwargs, **options)
        header = step.header.apply()
        result = step.body.apply((header.get(),))
        result.parent = header
        return result

    def _enqueue(self, depends_on: Any = None, pass_result: str | None = None) -> Any:
        header = self.header._enqueue(depends_on, pass_result)
        result = self.body._enqueue(_ids(header), "list")
        result.parent = header
        return result

    def __repr__(self) -> str:
        return f"chord({self.header.tasks!r}, {self.body!r})"


def signature(varies: Any, *args: Any, **kwargs: Any) -> Any:
    """``signature("tasks.add", args=(2, 2), countdown=10)``, from a name, a task, a dict with
    those keys, or another signature (which is copied)."""
    if isinstance(varies, _Step):
        return varies.clone()
    if isinstance(varies, dict):
        known = ("task", "args", "kwargs", "options", "immutable")
        return Signature(**{key: varies[key] for key in known if key in varies})
    return Signature(varies, *args, **kwargs)


def maybe_signature(value: Any, app: Any = None, clone: bool = False) -> Any:
    """``value`` as a signature; one that already is one is returned as it is."""
    if isinstance(value, _Step):
        return value.clone() if clone else value
    return signature(value) if isinstance(value, dict) else value


subtask = signature
maybe_subtask = maybe_signature


def _no_batches(*args: Any, **kwargs: Any) -> Any:
    raise unsupported("xmap, xstarmap and chunks", "Use group(task.s(x) for x in items).")


xmap = xstarmap = chunks = _no_batches

__all__ = [
    "Signature",
    "chain",
    "chord",
    "chunks",
    "group",
    "maybe_signature",
    "signature",
    "subtask",
    "xmap",
    "xstarmap",
]
