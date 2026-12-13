<p align="center">
  <img src="app/static/favicon.png" alt="ProofCouncil" width="96">
</p>

<h1 align="center">ProofCouncil</h1>

<p align="center">
  A local app for running, editing, and inspecting math-research agents.
</p>

<p align="center">
  <a href="https://www.python.org/downloads/"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white"></a>
  <a href="https://github.com/astral-sh/uv"><img alt="uv" src="https://img.shields.io/badge/Package%20manager-uv-DE5FE9"></a>
  <a href="LICENSE"><img alt="License MIT" src="https://img.shields.io/badge/License-MIT-green"></a>
</p>

ProofCouncil helps you run configurable proof agents, inspect execution traces, review costs, and iterate on workflow presets locally.

See [Fork changes](docs/fork_changes.md) for what this branch adds to ETH SRI’s ProofCouncil.

## Quick Start

This repository contains the workflow implementation and generic examples, not
research inputs or results. See [Public Release](docs/public_release.md) before
publishing source or building a distribution.

Install dependencies with [`uv`](https://github.com/astral-sh/uv):

```bash
uv sync
```

Set the provider keys needed by the agent you plan to run. The app and CLI both read your shell environment and a local `.env` file.

```bash
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
GOOGLE_API_KEY=...
```

Other supported key names include `XAI_API_KEY`, `GLM_API_KEY`, `DEEPSEEK_API_KEY`, `MOONSHOT_API_KEY`, `OPENROUTER_API_KEY`, `TOGETHER_API_KEY`, `STEPFUN_API_KEY`, and `TIIUAE_API_KEY`. You only need keys for the models used by your selected workflow.

API execution remains the default. The single-author research/cleanup workflow
also has an opt-in [subscription-only mode](docs/subscription_mode.md), using
Codex and Claude Code logins with paid API fallback disabled.

### Open Math OS

An Open Math OS bug can keep archived chats counting toward the 32-session
limit. By default, wait for all work to finish and manually archive and
unarchive the **project** every 32 worker chats. To automate this for a
dedicated worker project, see [Automatic project reset](#automatic-project-reset).

Use the `openmathos_research` preset with a Platform API key in
`OPENMATHOS_PLATFORM_KEY` or `~/.config/openmathos/platform.key` (mode 0600
on Linux). Set `OPENMATHOS_TEAM` and `OPENMATHOS_PROJECT` to the target
project. Run and resume with the same output location and run ID.

```bash
uv run python scripts/run_workflow.py --workflow openmathos_research \
  --problem problem.tex --run-id math-research
```

To explore strategies between literature search and drafting, see
[Strategy exploration](docs/strategy.md) for the Stellar Colosseum tree,
the prefilled idea variant, and small runs of both. The stage is off by default.

The researcher, critics, and compute worker run as Platform chats. The
coordinator keeps submission receipts, selected turn history, token usage,
and the current draft in the run directory. If the CLI exits while a Platform
turn is pending, repeat the command to reconnect. For concurrent coordinators
targeting one project, use one outputs root or set
`OPENMATHOS_COMPUTE_REGISTRY` to the same SQLite file on the coordinator host.
It admits two dedicated compute jobs per project. The coordinator starts
standard Platform chats and directs each role to use Proof Council's
delegation paths for compute and council requests.

#### Automatic project reset

Add `--input auto_reset_project=@true` to `openmathos_research` only for a
project reserved for these workers. **Archiving stops all tasks in the
project.** Use a manager credential and enable the option on every run
sharing the project, including resumes. Use the same host and
`OPENMATHOS_COMPUTE_REGISTRY` path for all of them. Start with an idle
project. Keep other users, reminders and unrelated background processes
out of it. Open Math OS does not restart those tasks on unarchive.

The coordinator counts distinct hosted sessions used since the last reset,
including individually archived chats. Reusing a chat counts once per cycle.
Stateless Model API calls, including the 32 Flash samples, use no chat slots.
At 32, new hosted submissions wait while existing turns finish and save their
results. A blocked delegated job keeps its ID. The author can yield its turn
and return to the same conversation after the job finishes. One coordinator
archives the project and restores it, then queued submissions continue.
A confirmed `vm_limit_exceeded` refusal can trigger an earlier reset if
the local count misses older sessions. Ordinary rate limits do not trigger it.

The [Platform API](https://os.openmathmodel.org/v1/openapi.json) does not
expose an exact live-agent count. Inspect `capacity.json` under
`<registry>.projects/<scope hash>/` for the phase, completed cycles and
in-flight receipt paths. An uncertain submission holds its place until its
owner reconciles it. Resume the same run with its original registry after an
interruption. The coordinator checks project state before retrying a reset.
An unknown unarchived chat, including a hidden one, blocks the archive.
Check that chat, let it finish and archive it before resuming.

#### Author delegation

Before starting a run, copy this checkout’s `.skill` directory into the
Open Math OS project Files root. The Author uses the
`proofcouncil-in-turn-delegation` skill to connect an invocation-local MCP
adapter to the coordinator's loopback
Streamable HTTP endpoint. Its tools are `proofcouncil_delegate` and
`proofcouncil_job_status`. Open Math OS exposes them to the model as
`plugin-proofcouncil-delegation_proofcouncil_delegate` and
`plugin-proofcouncil-delegation_proofcouncil_job_status`. The MCP endpoint gets
no Platform key: it only accepts idempotent requests in the run's project-local
SQLite queue and reads their status. Its loopback port is saved for resume.
The coordinator polls this queue while the Author's hosted turn is still open,
then launches a separate standard chat for each job. Compute uses Kimi K3.1 Pro
Max and independent review uses GLM 5.3 Max. Compute dispatch shares the same
two-seat registry as other Platform compute work, and every result, worker
session and artifact path is added to the tool report. Delegated review does
not replace the final fresh acceptance review.

The Author may use ordinary hosted research tools alongside the two registered
Proof Council tools; the coordinator rejects PaperSeek, native subagents, swarm
tools and Ultramath rather than maintaining a fragile allowlist.

Delegated `chat_say` submissions rejected with HTTP 429 remain running under
the same job ID and worker session. The coordinator schedules up to six retries
with exponential full-jitter backoff capped at 60 seconds and honors a longer
`Retry-After` delay when supplied. Tool reports and job-status responses include
`retry_count`, `next_retry_at`, and the latest error. HTTP receipts retain only
safe service codes and parsed retry delays, never arbitrary response text that
could echo credentials or prompts; other statuses still fail without a retry.

After a one-shot delegated worker reaches a terminal result or failure, the
coordinator calls `session_set_archived` to release its live-agent slot. Result,
artifact and usage persistence happens first; a completed job is never changed
back to pending for archive cleanup. Reports include `archived_at` and
`cleanup_error`, and unsuccessful archive attempts are retried on later polling
cycles. Reusable primary Author/critic chats are not archived mid-run.

Built-in web search is enabled by default. Set
`--input enable_literature_search=@false` to run without a search stage.

In the run directory, `platform/tool-report.json` lists observed hosted tool
calls and results, with the turn, session, and tool call ID. It also tracks
Proof Council search, compute, and council requests through dispatch and
completion, including disabled council requests. The report updates while
the coordinator polls and reuses the same entries after a resume. Completed
turns link to their raw Platform history. An Ultramath flag reflects tool or
runtime signals visible in that history. Platform chat tokens are recorded
when reported. Dollar cost is unknown when the Platform history omits it.

The default research preset allows three rounds and up to five hours.
A 15-minute polling window refreshes the connection to the same
Platform turn without sending another message. Reconnects appear in
`events.jsonl`.

## Use The App

The app is the main way to use ProofCouncil.

```bash
uv run python app/dev.py
```

Open <http://127.0.0.1:5002>.

From the home screen:

- **Run Agent**: choose a workflow preset, add or select problems, provide any missing API keys, and launch one or more runs.
- **View Runs**: inspect status, cost, wallclock time, execution graphs, messages, files, and final outputs from `outputs/<run-id>/`.
- **Edit Agent**: edit workflow presets from `configs/workflows/` in the local visual/YAML editor.
- **Create New Agent**: start a new workflow preset from the app.

The agent editor has many features, including:
- Visual DAG editor with drag-and-drop nodes, customizable prompts, inputs, outputs, models, and more. The interface is created to work as smoothly as possible, with common actions like copying (Ctrl+C) and pasting (Ctrl+V) nodes, and undo/redo (Ctrl+Z / Ctrl+Y).
- Agents can directly be used to edit the underlying YAML of an agent, allowing you to instruct your personal agent to edit the workflow you are working on. The DAG editor will automatically update to reflect any changes made to the YAML, and vice versa.

Saved problems live in `problems/`. Only the generic `example.txt` is tracked;
other local problem files are ignored. Run artifacts are written under `outputs/`
by default and are also ignored. Keep private research archives outside the
repository rather than relying on ignore rules when sharing a folder.

## Run From The CLI

Use the CLI when you want a scriptable single-problem run.

```bash
uv run python scripts/run_workflow.py \
  --workflow author_critic \
  --problem problems/example.txt
```

You can also pass an inline problem:

```bash
uv run python scripts/run_workflow.py \
  --workflow author_critic \
  --problem-text "Prove that there are infinitely many primes." \
  --problem-id infinitely_many_primes
```

Run output goes to `outputs/<run-id>/`. Start the app afterward and open **View Runs** to inspect the trace.

To continue an existing run:

```bash
uv run python scripts/run_workflow.py \
  --workflow author_critic \
  --restart-from <run-id>
```

Workflow presets are in `configs/workflows/`. Pass either a preset name such as `author_critic` or a YAML path such as `configs/workflows/author_critic.yaml`.

### Upgrading Existing Runs

After the Third Batch workflow update (PR #14), an older in-flight API run can
stop on resume with `Fresh critic recovery has unresolved provider work`.
Older provider receipts may lack the pricing/timing evidence now required to
settle missing usage. This can affect ordinary critic runs even with all new
optional modes disabled. With the final gate enabled, recovery can instead report
`Saved critic has unresolved provider work`. Neither message by itself means
the proof was rejected. Prefer finishing active runs on their original
revision. If migration is necessary, preserve the run artifacts and follow the
[API reconciliation procedure](docs/firstproof_batch3_workflow.md#migrating-in-flight-api-runs)
before resuming. Do not delete receipts or reset the spending ledger.

### Research Model Defaults

The Author/Critic research presets and prescreen use
`models/openai/gpt-6-astra-pro` for their OpenAI research roles. This sends
`model: gpt-6-astra` with `reasoning.mode: pro`, `reasoning.effort: max`, and
automatic reasoning summaries through the Responses API in background mode.
The Fable Author preset uses `models/anthropic/fable_51_max` (Claude Fable 5.1).
The default Council is GPT-6 Astra Pro, Claude Fable 5.1
(`models/anthropic/fable_51`) and Gemini 3.1 Pro; every council seat has the
provider's code sandbox and web search (OpenAI `code_interpreter` +
`web_search_preview`, Anthropic `code_execution` + `web_search`, Gemini
`codeExecution` + `googleSearch`) for independent experiments and literature
checks. Compute runs `gpt-6-astra` at `xhigh` reasoning effort through the
Codex CLI, billed with the `models/openai/gpt-6-astra` rates.

`models/openai/gpt-6-astra` and `models/openai/gpt-6-astra-max` select standard
mode; the `-max` suffix sets maximum reasoning effort without enabling Pro.
The previous Sol configs remain available for explicitly selecting Sol.
The Astra Max and Pro configs retain the existing timeout policy: 11,400
seconds per background attempt, a 14,000-second tool-loop wallclock cap,
and a retry at `high` effort after a background timeout (still Pro for the
Pro config). Preset and run budgets remain separate limits.

Two failure modes of long Astra/Sol calls are handled in `APIClient`:

- OpenAI currently kills sol/astra background responses server-side at about
  60 minutes (`status: failed`, `error.code: server_error`, empty output,
  `usage: null`). With `background_server_kill_after_s: 3300` such a failure
  counts as a background timeout, so the retry runs at the downgraded
  `background_timeout_reasoning_efforts` (`high`) instead of dying again.
- A response that ends with `status: incomplete` and
  `incomplete_details.reason: max_output_tokens` is followed by one wrap-up
  turn (`openai_continue_on_max_output_tokens`, at
  `openai_max_output_token_continuation_effort: high`): the trailing reasoning
  items are dropped, the conversation is replayed with a "wrap up now, finish
  file edits, give the final visible output" user message, and both responses
  are billed.

Astra token accounting uses $10 input, $1 cached input, $12.50 cache writes,
and $50 output per million tokens. Above 272,000 input tokens, input rates
double and output rates increase by 1.5 for the full request. Pro mode bills
aggregated model work at these token rates; reasoning tokens are included in
output usage, not charged again separately. See the
[Astra model documentation](https://developers.openai.com/api/docs/models/gpt-6-astra)
and [reasoning-mode guide](https://developers.openai.com/api/docs/guides/reasoning#reasoning-mode).

## Run First Proof

ProofCouncil includes a Docker setup for the First Proof harness. The harness expects one JSON file at `/data/input/input.json` and writes all results to `/data/output`.

### Input File

`input.json` can be either a list of problems or an object with a `problems` list. Each problem should include:

- `id`: a stable problem identifier used in output filenames.
- `latex`: the full problem statement. This can be a complete LaTeX document or just the problem text. This field is required.

Minimal example:

```json
{
  "problems": [
    {
      "id": "sqrt2",
      "latex": "Prove that \\sqrt{2} is irrational."
    },
    {
      "id": "infinitely-many-primes",
      "latex": "\\documentclass{article}\n\\begin{document}\nProve that there are infinitely many primes.\n\\end{document}"
    }
  ]
}
```

For the included smoke run, this file is already provided at
`smoke/input.json`.

### Secrets File

`smoke/secrets.env` is a local environment file for API keys. It is not an input problem file and should not be committed. The smoke workflow currently needs:

```bash
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
GOOGLE_API_KEY=...
```

Start from the template:

```bash
cp smoke/secrets.env.example smoke/secrets.env
# Fill in the keys in smoke/secrets.env.
```

### Smoke Run

The included end-to-end smoke check is:

```bash
./smoke/run_container.sh
```

This builds a Docker image, mounts `smoke/input.json` at `/data/input/input.json`, mounts `smoke/output_container/` at `/data/output`, passes `smoke/secrets.env` into the container, and runs `configs/workflows/firstproof_smoke_fast.yaml`.

Use the local non-Docker path when you only want to exercise the adapter:

```bash
./smoke/run_local.sh
```

### Harness Image

To build the image that the First Proof-style harness runs:

```bash
docker build -t proofcouncil-firstproof .
```

To run it manually with your own input and output directories:

```bash
docker run --rm \
  -v "$PWD/smoke/input.json":/data/input/input.json:ro \
  -v "$PWD/smoke/output_container":/data/output \
  --env-file smoke/secrets.env \
  proofcouncil-firstproof
```

A raw container run uses the default First Proof workflow. For smoke testing, prefer `./smoke/run_container.sh` because it selects the cheap workflow and sets the smoke-sized budget, page limit, and round count.

The submission image sets `FIRSTPROOF_WORKFLOW=firstproof_batch3` by default.
Its competition defaults are **10 simultaneous problems** and **$1,050 per
problem**, including research, council, Compute and cleanup ($10,500 planned
total for ten problems). These are cooperative spending limits, not a provider
billing guarantee. `FIRSTPROOF_MAX_PARALLEL` and
`FIRSTPROOF_BUDGET_USD_PER_QUESTION` override them for smaller tests.
It selects Astra Pro Author/Critic, one guide-driven rewrite followed by stateful
criticism and targeted repairs, and an exact-document 16-page submission gate.
Mathematical flaws return to research; unresolved attempts receive one unreviewed
partial-results rewrite at the shared 23-hour cutoff, with at most two mechanical
repairs and a preserved, exportable partial checkpoint. Explicit runtime environment
variables can select another preset, including `firstproof_smoke_fast` or the
legacy `firstproof_submission` workflow. The direct Python adapter retains its
legacy default when `FIRSTPROOF_WORKFLOW` is unset.

See
[the Batch 3 workflow notes](docs/firstproof_batch3_workflow.md) for phase
budgets, partial-result handling and remaining pre-submission tests. A container
run with credentials can incur API charges; use explicitly approved budgets.

Example:

```bash
docker run --rm \
  -v "$PWD/smoke/input.json":/data/input/input.json:ro \
  -v "$PWD/smoke/output_container":/data/output \
  --env-file smoke/secrets.env \
  proofcouncil-firstproof
```

Explicit `FIRSTPROOF_*` environment variables still override defaults.

First Proof outputs include per-problem `.tex` files, `solutions.json`, `run_summary.json`, `token_usage.jsonl`, and detailed workflow traces under `/data/output/workflow_runs/`.
