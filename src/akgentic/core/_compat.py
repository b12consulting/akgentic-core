"""Deprecated names and relocated classes: one table for code and for stored data.

A class's dotted path is part of two contracts. Code imports it, and the
serializer writes it into every persisted ``__model__`` / ``__type__`` tag. Moving
or renaming a class therefore needs both an import alias (for a deprecation
window) and a permanent redirect (for documents written before the move).

Both come from :data:`MOVED`. To move ``akgentic.core.foo.Bar`` to
``akgentic.core.baz.Bar``:

1. Add ``"akgentic.core.foo.Bar": Moved("akgentic.core.baz.Bar", since=..., remove_in=...)``.
   When a public name disappears from a namespace (a rename), add an entry for that path
   too, e.g. ``"akgentic.core.Bar"``: code imports it, stored tags use the defining module.
2. In ``akgentic/core/foo.py`` (keep the module as a shim if it otherwise goes away)
   add ``__getattr__ = deprecated_module_getattr(__name__)``. Importing the old
   name then works and emits a ``DeprecationWarning``.
3. At ``remove_in``, delete the shim's ``__getattr__`` line, but keep the
   :data:`MOVED` entry: :func:`~akgentic.core.utils.import_class` keeps
   redirecting old tags, and documents self-migrate when they are saved again.

This module is internal. The table and helpers are not part of the public API.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
from typing import Any


@dataclass(frozen=True)
class Moved:
    """Where a relocated or renamed name lives now.

    Attributes:
        new: Full dotted path of the current location, e.g. ``"akgentic.core.Akgent"``.
        since: akgentic-core version that introduced the move.
        remove_in: Version in which the import alias goes away. The stored-data
            redirect stays.
    """

    new: str
    since: str
    remove_in: str


MOVED: dict[str, Moved] = {}
"""Old dotted path -> new location. Entries are never removed (stored data needs them)."""


def resolve_class_path(class_path: str) -> str:
    """Follow :data:`MOVED` redirects, including chains, to the current class path."""
    seen: set[str] = set()
    while class_path in MOVED and class_path not in seen:
        seen.add(class_path)
        class_path = MOVED[class_path].new
    return class_path


def deprecated_module_getattr(module_name: str) -> Callable[[str], Any]:
    """Build a PEP 562 ``__getattr__`` that serves the module's deprecated names.

    Args:
        module_name: The ``__name__`` of the module installing the hook.

    Returns:
        A function to assign to the module's ``__getattr__``.
    """

    def __getattr__(name: str) -> Any:  # noqa: N807 - PEP 562 hook name
        old = f"{module_name}.{name}"
        entry = MOVED.get(old)
        if entry is None:
            raise AttributeError(f"module {module_name!r} has no attribute {name!r}")
        target = resolve_class_path(old)
        warnings.warn(
            f"{old} is deprecated since akgentic-core {entry.since} and will be removed in "
            f"{entry.remove_in}; use {target} instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        module_path, attr = target.rsplit(".", 1)
        return getattr(import_module(module_path), attr)

    return __getattr__
