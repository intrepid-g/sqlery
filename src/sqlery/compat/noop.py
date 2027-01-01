"""How the RQ and Celery compatibility layers treat what sqlery does not have.

Two cases, and only two:

* doing nothing is harmless (a broker URL, a prefetch count): the name can be imported, set and
  called, does nothing, and :func:`warn_noop` gives a :class:`CompatWarning`, once per feature
  and place, that says what to use instead;
* doing nothing would lose or misdirect work, or return a false answer:
  :class:`CompatNotSupportedError` is raised.

Turn the warnings off, or into errors, with the standard filters::

    warnings.filterwarnings("ignore", category=CompatWarning)
    warnings.filterwarnings("error", category=CompatWarning)
"""

from __future__ import annotations

import os
import sys
import warnings

__all__ = ["CompatNotSupportedError", "CompatWarning", "caller", "unsupported", "warn_noop"]

_COMPAT_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep

_SKIP = (_COMPAT_DIR, "<frozen ")

# (feature, file, line) already warned about in this process.
_seen: set[tuple[str, str, int]] = set()


class CompatWarning(UserWarning):
    """A feature of RQ or Celery that sqlery accepts and ignores."""


class CompatNotSupportedError(NotImplementedError):
    """A feature of RQ or Celery that sqlery does not have and cannot safely ignore."""


def caller() -> tuple[str, int]:
    """File and line of the nearest frame outside ``sqlery.compat`` (and frozen modules)."""
    frame = sys._getframe(1)
    while frame.f_back is not None and frame.f_code.co_filename.startswith(_SKIP):
        frame = frame.f_back
    return frame.f_code.co_filename, frame.f_lineno


def warn_noop(feature: str, instead: str, place: tuple[str, int] | None = None) -> None:
    """Warn that ``feature`` does nothing in sqlery, once per feature and calling line.

    Args:
        feature: Name as the user wrote it, e.g. ``"broker_url"``.
        instead: What to use instead, as a sentence.
        place: ``(file, line)`` to report; default the caller outside ``sqlery.compat``.
    """
    filename, lineno = place or caller()
    key = (feature, filename, lineno)
    if key in _seen:
        return
    warnings.warn_explicit(
        f"{feature} does nothing in sqlery. {instead}", CompatWarning, filename, lineno
    )
    _seen.add(key)  # after the warning: a filter that raises must raise every time


def unsupported(feature: str, instead: str) -> CompatNotSupportedError:
    """The error to raise for ``feature``; ``instead`` says what to use."""
    return CompatNotSupportedError(f"{feature} is not supported by sqlery. {instead}")
