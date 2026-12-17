"""Public API contract for akgentic-core.

The public API is the ``__all__`` of the namespaces in :data:`PUBLIC_NAMESPACES`.
Everything else is internal, even when its name has no leading underscore.

These tests make every change to that surface deliberate:

* ``tests/public_api_snapshot.json`` records each public name and the dotted path
  of the object behind it. That path is also what the serializer writes into stored
  documents, so a moved class is a wire-format change, not only an import change.
* Removing or moving a public name needs an entry in ``akgentic.core._compat.MOVED``
  (deprecated import alias + stored-data redirect) before the snapshot may change.
* After a deliberate change, regenerate the snapshot::

      UPDATE_API_SNAPSHOT=1 uv run pytest tests/test_api_contract.py
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import os
import pathlib
import re
import sys
import types
import warnings
from typing import Any, TypeVar

import pytest

from akgentic.core import _compat
from akgentic.core.utils import import_class

PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = PACKAGE_ROOT / "src"
SNAPSHOT = pathlib.Path(__file__).with_name("public_api_snapshot.json")

PUBLIC_NAMESPACES = (
    "akgentic.core",
    "akgentic.core.messages",
    "akgentic.core.utils",
    "akgentic.core.diagnostics",
)

# Names without a leading underscore that are deliberately NOT public. Adding a new
# module-level name forces a choice: export it, prefix it with ``_``, or list it here.
INTERNAL = {
    "akgentic.core.actor_system_impl.ActorSystemListener",  # see API-002 review rule
    "akgentic.core.actor_system_impl.ProxyWrapper",
    "akgentic.core.actor_system_impl.T",
    "akgentic.core.agent.ConfigType",
    "akgentic.core.agent.StateType",
    "akgentic.core.agent.ProxyWrapper",
    "akgentic.core.agent_config.ReadOnlyField",
    "akgentic.core.diagnostics.memory.DEFAULT_HEAP_LEAK_BYTES",
    "akgentic.core.diagnostics.memory.DEFAULT_OBJECT_LEAK_COUNT",
    "akgentic.core.orchestrator.Event",
}


def _object_path(obj: Any, fallback: str) -> str:
    """The dotted path that identifies *obj*; for classes, the serialized type tag."""
    if isinstance(obj, TypeVar):
        return f"typevar:{obj.__name__}"
    module = getattr(obj, "__module__", None)
    qualname = getattr(obj, "__qualname__", None)
    if module is None or qualname is None:
        return f"value:{fallback}"
    if not module.startswith("akgentic."):
        return f"external:{module.split('.')[0]}.{qualname}"
    return f"{module}.{qualname}"


def _current_api() -> dict[str, dict[str, str]]:
    api: dict[str, dict[str, str]] = {}
    for ns in PUBLIC_NAMESPACES:
        mod = importlib.import_module(ns)
        api[ns] = {name: _object_path(getattr(mod, name), name) for name in sorted(mod.__all__)}
    return api


def _public_objects() -> list[tuple[str, Any]]:
    out = []
    for ns in PUBLIC_NAMESPACES:
        mod = importlib.import_module(ns)
        out.extend((f"{ns}.{name}", getattr(mod, name)) for name in mod.__all__)
    return out


# --------------------------------------------------------------------------- #
# Surface                                                                     #
# --------------------------------------------------------------------------- #


def test_every_name_in_all_resolves() -> None:
    for ns in PUBLIC_NAMESPACES:
        mod = importlib.import_module(ns)
        assert len(mod.__all__) == len(set(mod.__all__)), f"duplicate names in {ns}.__all__"
        missing = [n for n in mod.__all__ if not hasattr(mod, n)]
        assert not missing, f"{ns}.__all__ lists names it does not define: {missing}"


def test_public_api_matches_snapshot() -> None:
    current = _current_api()
    if os.environ.get("UPDATE_API_SNAPSHOT"):
        SNAPSHOT.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
    recorded: dict[str, dict[str, str]] = json.loads(SNAPSHOT.read_text())

    broken: list[str] = []
    changed: list[str] = []
    for ns in sorted(set(recorded) | set(current)):
        old, new = recorded.get(ns, {}), current.get(ns, {})
        for name in sorted(set(old) | set(new)):
            before, after = old.get(name), new.get(name)
            if before == after:
                continue
            changed.append(f"{ns}.{name}: {before} -> {after}")
            if after is None and f"{ns}.{name}" not in _compat.MOVED:
                broken.append(f"removed {ns}.{name} without a deprecated alias")
            elif (
                before is not None
                and after is not None
                and before.startswith("akgentic.")
                and _compat.resolve_class_path(before) != after
            ):
                broken.append(f"moved {before} -> {after}: stored documents would not load")

    assert not broken, (
        "Breaking public API change. Add an entry to akgentic.core._compat.MOVED "
        "(see its module docstring), then update the snapshot.\n  " + "\n  ".join(broken)
    )
    assert not changed, (
        "Public API changed. If deliberate, run "
        "`UPDATE_API_SNAPSHOT=1 uv run pytest tests/test_api_contract.py` and commit "
        "the snapshot.\n  " + "\n  ".join(changed)
    )


def test_deprecated_names_still_import() -> None:
    for old in _compat.MOVED:
        module_path, name = old.rsplit(".", 1)
        try:
            module = importlib.import_module(module_path)
        except ModuleNotFoundError:
            continue  # alias period over and shim removed; the data redirect remains
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            if not hasattr(module, name):
                continue  # alias removed at remove_in
        assert any(issubclass(w.category, DeprecationWarning) for w in caught), old


def test_no_unclassified_public_names() -> None:
    exported = {id(obj) for _, obj in _public_objects()}
    exported_names = {path.rsplit(".", 1)[1] for path, _ in _public_objects()}
    unclassified = []
    for path in sorted((SRC / "akgentic" / "core").rglob("*.py")):
        if path.name == "__init__.py" or path.name.startswith("_"):
            continue
        modname = ".".join(path.relative_to(SRC).with_suffix("").parts)
        module = importlib.import_module(modname)
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
            elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                name = node.targets[0].id
                if name == "logger":
                    continue
            else:
                continue
            if name.startswith("_") or f"{modname}.{name}" in INTERNAL:
                continue
            obj = getattr(module, name, None)
            if id(obj) in exported or (obj is not None and name in exported_names):
                continue
            unclassified.append(f"{modname}.{name}")
    assert not unclassified, (
        "Public-looking names that are neither exported nor marked internal. Export them "
        "from a public namespace, prefix them with `_`, or add them to INTERNAL:\n  "
        + "\n  ".join(unclassified)
    )


# --------------------------------------------------------------------------- #
# Documentation                                                               #
# --------------------------------------------------------------------------- #


def test_public_objects_and_methods_have_docstrings() -> None:
    missing = []
    for path, obj in _public_objects():
        if not getattr(obj, "__module__", "").startswith("akgentic."):
            continue
        if not (inspect.isclass(obj) or inspect.isfunction(obj)):
            continue
        if not obj.__doc__:
            missing.append(path)
        if inspect.isclass(obj):
            for attr, value in vars(obj).items():
                if attr.startswith("_"):
                    continue
                func = value.__func__ if isinstance(value, (classmethod, staticmethod)) else value
                func = func.fget if isinstance(func, property) else func
                if inspect.isfunction(func) and not func.__doc__:
                    missing.append(f"{path}.{attr}")
    assert not missing, "Public API without docstrings:\n  " + "\n  ".join(missing)


def _readme_imports() -> list[tuple[int, str, list[str]]]:
    text = (PACKAGE_ROOT / "README.md").read_text()
    found = []
    for block in re.finditer(r"```python\n(.*?)```", text, re.S):
        line_offset = text[: block.start()].count("\n") + 1
        try:
            tree = ast.parse(block.group(1))
        except SyntaxError:
            continue  # illustrative fragment
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("akgentic."):
                found.append(
                    (line_offset + node.lineno, node.module or "", [a.name for a in node.names])
                )
    return found


def test_readme_imports_resolve_through_public_namespaces() -> None:
    problems = []
    for line, module, names in _readme_imports():
        if module.startswith("akgentic.core") and module not in PUBLIC_NAMESPACES:
            problems.append(f"README.md:{line} imports from internal module {module}")
            continue
        try:
            mod = importlib.import_module(module)
        except ImportError:
            continue  # another distribution (akgentic-llm, ...), not installed here
        for name in names:
            if not hasattr(mod, name):
                problems.append(f"README.md:{line} {module} has no {name}")
            elif module.startswith("akgentic.core") and name not in mod.__all__:
                problems.append(f"README.md:{line} {module}.{name} is not in __all__")
    assert not problems, "\n".join(problems)


# --------------------------------------------------------------------------- #
# Deprecation / relocation machinery                                          #
# --------------------------------------------------------------------------- #


@pytest.fixture
def shim_module(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """A throwaway module whose ``OldName`` moved to ``akgentic.core.Akgent``."""
    module = types.ModuleType("akgentic.core._test_shim")
    module.__getattr__ = _compat.deprecated_module_getattr(module.__name__)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setitem(
        _compat.MOVED,
        "akgentic.core._test_shim.OldName",
        _compat.Moved("akgentic.core.Akgent", since="0.0", remove_in="9.9"),
    )
    return module


def test_deprecated_alias_warns_and_returns_new_object(shim_module: types.ModuleType) -> None:
    from akgentic.core import Akgent

    with pytest.warns(DeprecationWarning, match=r"_test_shim\.OldName.*akgentic\.core\.Akgent"):
        assert shim_module.OldName is Akgent


def test_unknown_attribute_still_raises(shim_module: types.ModuleType) -> None:
    with pytest.raises(AttributeError):
        _ = shim_module.NotThere


def test_import_class_follows_relocation_silently(shim_module: types.ModuleType) -> None:
    from akgentic.core import Akgent

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert import_class("akgentic.core._test_shim.OldName") is Akgent


def test_relocation_chains_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(_compat.MOVED, "a.X", _compat.Moved("b.X", "1", "2"))
    monkeypatch.setitem(_compat.MOVED, "b.X", _compat.Moved("c.X", "1", "2"))
    assert _compat.resolve_class_path("a.X") == "c.X"
    assert _compat.resolve_class_path("unrelated.Y") == "unrelated.Y"
