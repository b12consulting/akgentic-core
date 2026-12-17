"""Rewrite deep ``akgentic.core`` imports to the public namespaces.

``from akgentic.core.messages.orchestrator import SentMessage`` becomes
``from akgentic.core.messages import SentMessage``. Names that have no public home
stay where they are and are reported, so each can get an export or a decision.

Usage (dry run by default; run ``ruff check --fix --select I`` afterwards)::

    uv run python scripts/migrate_core_imports.py PATH [PATH ...] [--write]
    uv run python scripts/migrate_core_imports.py --ruff-config

``--ruff-config`` prints a ``[tool.ruff.lint.flake8-tidy-imports.banned-api]`` table
for consumer packages, so new deep imports fail lint (rule TID251).
"""

from __future__ import annotations

import argparse
import ast
import collections
import importlib
import pathlib
import pkgutil
import sys

PUBLIC_NAMESPACES = (
    "akgentic.core",
    "akgentic.core.messages",
    "akgentic.core.utils",
    "akgentic.core.diagnostics",
)
SKIP_DIRS = {".venv", "node_modules", ".git", "worktrees"}


def public_homes() -> dict[str, str]:
    """Map each public name to the namespace that exports it (first wins)."""
    homes: dict[str, str] = {}
    for ns in PUBLIC_NAMESPACES:
        for name in importlib.import_module(ns).__all__:
            homes.setdefault(name, ns)
    return homes


def internal_modules() -> list[str]:
    """Every akgentic.core module that is not a public namespace."""
    import akgentic.core as core

    found = []
    for info in pkgutil.walk_packages(core.__path__, "akgentic.core."):
        if info.name not in PUBLIC_NAMESPACES and not info.name.rsplit(".", 1)[1].startswith("_"):
            found.append(info.name)
    return sorted(found)


def rewrite(source: str, homes: dict[str, str]) -> tuple[str, list[str]]:
    """Return the rewritten source and the names that have no public home."""
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    leftovers: list[str] = []
    edits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ImportFrom) and node.module and node.level == 0):
            continue
        if not node.module.startswith("akgentic.core.") or node.module in PUBLIC_NAMESPACES:
            continue
        indent = lines[node.lineno - 1][: node.col_offset]
        groups: dict[str, list[str]] = collections.defaultdict(list)
        for alias in node.names:
            text = alias.name + (f" as {alias.asname}" if alias.asname else "")
            home = homes.get(alias.name)
            # Only redirect when the public object is the same one the deep path names.
            if home and getattr(importlib.import_module(home), alias.name) is getattr(
                importlib.import_module(node.module), alias.name, None
            ):
                groups[home].append(text)
            else:
                groups[node.module].append(text)
                if not alias.name.startswith("_"):
                    leftovers.append(f"{node.module}.{alias.name}")
        if set(groups) == {node.module}:
            continue
        new = "".join(
            f"{indent}from {mod} import {', '.join(sorted(names))}\n"
            for mod, names in sorted(groups.items())
        )
        edits.append((node.lineno - 1, node.end_lineno or node.lineno, new))
    for start, end, new in sorted(edits, reverse=True):
        lines[start:end] = [new]
    return "".join(lines), leftovers


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", type=pathlib.Path)
    parser.add_argument("--write", action="store_true", help="apply the changes")
    parser.add_argument("--ruff-config", action="store_true", help="print a TID251 ban list")
    args = parser.parse_args()

    if args.ruff_config:
        msg = "Internal to akgentic-core; import from " + ", ".join(PUBLIC_NAMESPACES)
        print("[tool.ruff.lint.flake8-tidy-imports.banned-api]")
        for mod in internal_modules():
            print(f'"{mod}".msg = "{msg}."')
        return 0

    homes = public_homes()
    changed = 0
    leftovers: collections.Counter[str] = collections.Counter()
    for root in args.paths:
        files = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in files:
            if SKIP_DIRS.intersection(path.parts) or "akgentic-core" in path.parts:
                continue
            source = path.read_text()
            try:
                new, left = rewrite(source, homes)
            except SyntaxError:
                continue
            leftovers.update(left)
            if new != source:
                changed += 1
                print(f"{'rewrote' if args.write else 'would rewrite'} {path}")
                if args.write:
                    path.write_text(new)
    print(f"\n{changed} file(s) {'changed' if args.write else 'to change'}.")
    if leftovers:
        print("Names without a public home (export them or mark them internal):")
        for name, count in leftovers.most_common():
            print(f"  {count:4}  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
