# What this ProofCouncil fork adds

Compared with [ETH SRI’s ProofCouncil at `1fcd5e5`](https://github.com/eth-sri/proof-council/tree/1fcd5e51df23a3e458048da8c3b51da3a739ca50),
this branch adds an optional [Open Math OS workflow](../README.md#open-math-os).
The existing workflows remain available.

## Research and review

`openmathos_research` starts with a literature search, then an author drafts a
proof and revises it in response to criticism. The author can request computation
or, when enabled, a three-model council. Acceptance requires the author to mark
the draft ready and both the regular critic and a fresh reviewer to accept it.
The default limit is three rounds or five hours. The book continuation preset
allows 20 rounds or 24 hours.

An optional [strategy stage](strategy.md) now runs between search and drafting.
The paper mode samples overlapping groups of strategies with their critiques.
The diversity mode first has DeepSeek Flash suggest short ideas and Kimi group
duplicates and develop one card per group. Both give the author a synthesis
and its critique. A single sampled card cannot also be passed to the author
as an alternative. The review and acceptance rules stay the same.

## Delegation and recovery

The author can keep working while separate chats compute or review a specific
claim. Two local MCP tools submit jobs and check their status. A SQLite queue
reuses identical requests, schedules retries after rate limits, and records
results before the coordinator archives worker chats.

Run receipts let the coordinator reconnect after an interruption without
resending a submitted prompt. The run directory holds the draft, turn history
and `platform/tool-report.json`. Delegated worker usage appears separately in
the report. Workflow totals include primary turns and strategy calls. The
Model API configs assume free compute.

An Open Math OS bug can keep archived chats counting against the limit.
Dedicated projects can [opt into automatic reset](../README.md#automatic-project-reset).
At 32 distinct hosted chats the coordinators pause new submissions, finish
active turns, archive and unarchive the project once, then resume queued
work. The shared checkpoint also handles interrupted resets. Other projects
still require a manual reset.

## Maintenance

Overlapping council polls now share one dispatch pass, preventing duplicate
worker requests. Failed setup releases the compute slot, while an uncertain
submission keeps it reserved until the coordinator can confirm the outcome.
Offline tests cover both cases. The live smoke check compares author and worker
session IDs. SQLite connections close after each transaction.

Update this summary with every repository change. The [GitHub check](../.github/workflows/fork-changes.yml)
flags pushes and pull requests that leave it unchanged. Keep private research
and run data out of it.
