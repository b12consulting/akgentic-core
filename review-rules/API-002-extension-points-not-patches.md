---
id: API-002
title: Behaviour is extended through supported hooks, not by patching core internals
severity: warn
applies_to: ["src/**/*.py"]
---
## Why
Consumers (infra-enterprise's actor-flow logging, for example) wrap
`ExecutionContext.tell`, `ActorSystemListener.on_receive` and `Akgent.on_receive`
at runtime. That ties them to private structure: any refactor in core silently
disables or double-wraps the behaviour, and no test in core can see it.

## Flag when
- Code outside akgentic-core assigns to an attribute of a class or module from
  `akgentic.core` (monkeypatching), outside tests.
- akgentic-core changes a method that a known consumer patches without providing,
  or pointing to, a supported hook.
- A new consumer need is met by importing an `INTERNAL` name instead of asking for
  an extension point (subscriber, observer, overridable hook).

## Don't flag when
- Tests patch internals to inject faults or observe calls.
- The patch is removed in the same change in favour of a public hook.

## Example
Instead of wrapping `ExecutionContext.tell`, register a message observer through
`EventSubscriber` / `AkgentStateObserver`, or add a documented tracing hook to core.
