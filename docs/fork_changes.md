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

## Delegation and recovery

The author can keep working while separate chats compute or review a specific
claim. Two local MCP tools submit jobs and check their status. A SQLite queue
reuses identical requests, schedules retries after rate limits, and records
results before the coordinator archives worker chats.

Run receipts let the coordinator reconnect after an interruption without
resending a submitted prompt. The run directory holds the draft, turn history
and `platform/tool-report.json`. Delegated worker usage appears separately in
the report. The workflow’s token and cost totals cover the primary turns only.

## Maintenance

Overlapping council polls now share one dispatch pass, preventing duplicate
worker requests. Failed setup releases the compute slot, while an uncertain
submission keeps it reserved until the coordinator can confirm the outcome.
Offline tests cover both cases. The live smoke check compares author and worker
session IDs. SQLite connections close after each transaction.

Update this summary with every repository change. The [GitHub check](../.github/workflows/fork-changes.yml)
flags pushes and pull requests that leave it unchanged. Keep private research
and run data out of it.
