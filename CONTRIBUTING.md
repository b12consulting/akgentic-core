# Contributing to Akgentic v2

## Development Setup

1. Clone the repository
2. Install uv: https://docs.astral.sh/uv/getting-started/installation/
3. Install dependencies:
   ```bash
   cd akgentic-core
   uv sync --dev
   ```

## Code Quality Requirements

All contributions must pass these checks before merging:

### Type Checking (mypy)

```bash
uv run mypy src/
```

- Strict mode enabled (no untyped definitions allowed)
- All public APIs must have complete type annotations
- Use Python 3.12+ type syntax (`|` for unions, not `Optional`)

### Linting (ruff)

```bash
# Check for issues
uv run ruff check src/

# Auto-fix issues
uv run ruff check --fix src/
```

- Rules enforced: E, F, I, N, UP, ANN, ASYNC
- Line length: 100 characters

### Testing (pytest)

```bash
# Run tests
uv run pytest

# Run with coverage
uv run pytest --cov=src/akgentic --cov-report=term-missing
```

- Minimum 80% code coverage required
- All public APIs must have unit tests

## Type Hint Guidelines

Use modern Python 3.12+ type syntax:

```python
# Correct
def get_agent(self, agent_id: str) -> ActorRef | None: ...
self.state_dict: dict[str, BaseState | dict] = {}

# Incorrect (old style)
from typing import Optional, Dict, Union
def get_agent(self, agent_id: str) -> Optional[ActorRef]: ...
```

## Docstring Style

Use Google-style docstrings for all public APIs:

```python
def create_agent(self, config: AgentConfig) -> ActorRef:
    """Create and start a new agent actor.

    Args:
        config: Configuration object for the agent

    Returns:
        Reference to the created actor

    Raises:
        ValueError: If config is invalid
    """
```

## Pull Request Checklist

Before submitting a PR:

- [ ] `uv run mypy src/` passes with zero errors
- [ ] `uv run ruff check src/` passes with zero violations
- [ ] `uv run pytest` passes with 80%+ coverage
- [ ] All public APIs have type hints
- [ ] All public APIs have Google-style docstrings

## Public API

The public API is the `__all__` of `akgentic.core`, `akgentic.core.messages`,
`akgentic.core.utils` and `akgentic.core.diagnostics`. Every other module is internal,
even without a leading underscore. Note that a class's module path is also written
into stored documents (`__model__` tags), so moving a class is a data change too.

- Adding, removing or moving a public name fails `tests/test_api_contract.py` until
  you regenerate the snapshot: `UPDATE_API_SNAPSHOT=1 uv run pytest tests/test_api_contract.py`.
  A breaking change is refused, and the snapshot left as it was, until `MOVED` covers it.
- Removing, renaming or moving a public name needs an entry in
  `src/akgentic/core/_compat.py` (`MOVED`): it gives a deprecated import alias for one
  release cycle and a permanent redirect for stored documents. See that module's docstring.
- A new module-level name must be exported, prefixed with `_`, or listed in `INTERNAL`
  in the contract test.
- Consumers can migrate deep imports with `scripts/migrate_core_imports.py`, and
  block new ones with the TID251 table that `--ruff-config` prints.
- Review rules for API changes live in `review-rules/`.
