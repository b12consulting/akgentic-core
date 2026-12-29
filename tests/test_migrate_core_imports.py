"""Tests for the consumer codemod ``scripts/migrate_core_imports.py``."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import types

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "migrate_core_imports.py"


@pytest.fixture(scope="module")
def codemod() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("migrate_core_imports", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plain_import_is_rewritten(codemod: types.ModuleType) -> None:
    source = "from akgentic.core.agent import (\n    Akgent,\n)\n"
    new, leftovers, manual = codemod.rewrite(source, codemod.public_homes())
    assert new == "from akgentic.core import Akgent\n"
    assert (leftovers, manual) == ([], [])


@pytest.mark.parametrize(
    "source",
    [
        "from akgentic.core.agent import Akgent  # noqa: F401\n",
        "from akgentic.core.agent import (\n    Akgent,  # noqa: F401\n)\n",
        "from akgentic.core.agent import Akgent; import os\n",
        "import os; from akgentic.core.agent import Akgent\n",
    ],
)
def test_import_with_a_comment_or_other_code_is_left_alone(
    codemod: types.ModuleType, source: str
) -> None:
    new, _, manual = codemod.rewrite(source, codemod.public_homes())
    assert new == source
    assert manual == [1]


def test_skip_dirs_are_relative_to_the_given_root(
    codemod: types.ModuleType,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "worktrees" / "feature"
    (root / ".venv").mkdir(parents=True)
    source = "from akgentic.core.agent import Akgent\n"
    (root / "app.py").write_text(source)
    (root / ".venv" / "lib.py").write_text(source)

    monkeypatch.setattr(sys, "argv", ["migrate_core_imports.py", str(root), "--write"])
    assert codemod.main() == 0

    assert (root / "app.py").read_text() == "from akgentic.core import Akgent\n"
    assert (root / ".venv" / "lib.py").read_text() == source
    assert "1 file(s) changed." in capsys.readouterr().out
