---
name: proofcouncil-in-turn-delegation
description: Connect to Proof Council's in-turn compute and independent-review tools in an Open Math OS Author chat.
---

# Proof Council in-turn delegation

`proofcouncil_delegate(role, task, draft_ref)` starts one compute or independent-review job and returns a job ID immediately. `proofcouncil_job_status(job_id)` returns its state and, when ready, its result and artifact paths. Authors may use ordinary read/edit/search/PDF/bounded-shell tools for their own manuscript, sources and checks, plus these two tools for delegated work. Do not use PaperSeek, Ultramath, swarms, native subagents, reminders or unmanaged future turns.

The Author turn supplies an exact `mcp_connect` request whose loopback HTTP URL
is owned by its run's coordinator. Do not change that URL or put a Platform key
in the MCP connection.

1. Call `mcp_connect` with the supplied name, URL and both selected tools.
2. The tools become available to the model on its next tool cycle as:
   - `plugin-proofcouncil-delegation_proofcouncil_delegate`
   - `plugin-proofcouncil-delegation_proofcouncil_job_status`
3. Call `proofcouncil_delegate` with `role` (`compute` or `review`), a focused
   `task`, and `draft_ref` identifying the exact draft. It returns immediately
   with a job ID. Continue your own work and poll `proofcouncil_job_status`.
   Completed responses include the worker result and artifact paths.

Identical delegate arguments are idempotent: a transport retry returns the
original job rather than dispatching another worker. Do not use Ultramath or
PaperSeek. Delegated review does not replace the workflow's final fresh
acceptance review.
