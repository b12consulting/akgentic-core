---
id: API-001
title: Changes to akgentic-core's public API are deliberate, documented and non-breaking
severity: block
applies_to: ["src/akgentic/core/**/*.py", "tests/public_api_snapshot.json", "README.md"]
---
## Why
The public API is the `__all__` of `akgentic.core`, `akgentic.core.messages`,
`akgentic.core.utils` and `akgentic.core.diagnostics`. Every other akgentic module
builds on it, and a class's dotted path is also written into stored team documents.
A rename or move therefore breaks both code and persisted data.

## Flag when
- `tests/public_api_snapshot.json` loses a name, or a path in it changes, and
  `src/akgentic/core/_compat.py` gets no matching `MOVED` entry.
- A `MOVED` entry is deleted. The import alias may go at `remove_in`; the entry stays.
- A name is added to `__all__` with no README mention and no docstring that says
  when to use it.
- A public signature changes incompatibly: a parameter is removed, renamed,
  reordered or newly required, a return type narrows, or an exception type changes,
  and the version bump is not a major one.
- A public name takes or returns a type that is not public itself.
- README examples import from an implementation module (`akgentic.core.agent`,
  `akgentic.core.messages.orchestrator`, ...) instead of a public namespace.

## Don't flag when
- Tests import internal modules of this package.
- A name is added to `INTERNAL` in `tests/test_api_contract.py` and is used only
  inside akgentic-core.
- A new optional keyword parameter with a default is added.

## Example
Renaming `WarningError` to `HandlerWarning`: export `HandlerWarning`, add
`"akgentic.core.WarningError": Moved("akgentic.core.agent.HandlerWarning", since="1.6.0", remove_in="2.0.0")`
and `"akgentic.core.agent.WarningError"` likewise, install
`__getattr__ = deprecated_module_getattr(__name__)` in both modules, regenerate the
snapshot, and note the deprecation in the release notes.
