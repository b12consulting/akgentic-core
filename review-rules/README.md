# Review rules

One file per rule, read by the `rule-review` plugin. A rule only runs when its
`applies_to` globs match the change.

Mechanical checks live in `tests/test_api_contract.py` instead, where they block
the build: the `__all__` snapshot, deprecated aliases, unclassified public names,
docstrings, and README imports. These rules cover the judgement a test cannot make.

Rule format: front matter with `id`, `title`, `severity` (`block` | `warn` | `info`),
`applies_to` (JSON list of globs), then `## Why`, `## Flag when`, `## Don't flag when`,
`## Example`.
