# Strategy exploration before drafting

The optional `strategy` input adds one round of exploration to
[`openmathos_research`](../README.md#open-math-os). It runs after literature
search and before the first author turn. Leave the input out for the original
workflow. Each author revision receives the same unverified advice. The
workflow keeps it out of the critics’ supporting evidence.

## Try a small run

Use the usual Platform setup. Also set `OPENMATHOS_API_KEY` for the Open Math OS
Model API. Keep both keys outside the repository. These examples launch the
**whole workflow**, including the author and reviews.

```bash
uv run python scripts/run_workflow.py --workflow openmathos_research \
  --problem problem.tex --run-id paper-small \
  --input 'strategy=@{"mode":"paper","candidates":6,"widths":[3,1],"sample_size":3}'

uv run python scripts/run_workflow.py --workflow openmathos_research \
  --problem problem.tex --run-id diversity-small \
  --input 'strategy=@{"mode":"diversity","candidates":12,"widths":[3,1],"sample_size":3}'
```

The final synthesis and its independent critique use two isolated Platform
chats with Kimi K3.1 Pro Max. Earlier batches use stateless Model API calls
so the tree does not consume a hosted chat per worker. With only a Platform
key, try `strategy=@{"mode":"paper","candidates":2,"widths":[1],"hosted_workers":true}`
for six strategy chats. This switch runs **all** Kimi turns as separate chats.
Keep hosted runs small and allow room for the rest of the workflow. After
every 32 hosted chats, reset the project manually or enable
[automatic reset](../README.md#automatic-project-reset) for dedicated projects.

## How the two modes work

**Paper.** This implements the within-stage procedure in
[Stellar Colosseum, §4.1, Table 1 and Appendix A](https://arxiv.org/pdf/2609.15983).
Independent explorers draft strategy cards. A fresh falsifier attacks each one.
At every transition, each synthesizer independently samples distinct cards
uniformly, with their critiques. Samples may overlap or miss a card. A
synthesizer can combine ideas, repair errors and keep minority routes. A new
falsifier sees the result and the sampled critiques, even at the root.
ProofCouncil retains its own author and review loop. The paper’s separate
readiness gate, decomposition and re-exploration loop are outside this stage.

**Diversity.** Each DeepSeek V4.1 Flash call requests one short idea with
`reasoning_effort: none`. An assigned opening goes in a final assistant message
with `prefix: true`. This is steering. Literal continuation is unconfirmed.
Twenty-five math-oriented openings are shuffled without replacement per cycle.
Kimi groups equivalent mechanisms, assigning each source ID exactly once.
Invalid groupings get one retry, then stop the stage. A separate Kimi worker
expands each group’s representative. The same critique and synthesis tree
then runs over those cards. The root may also pass up to two distinct
alternatives from its sample to the author with their critiques.

## Scale and compare

Both modes default to 32 candidates, synthesis widths `[16,8,5,1]`, sample size
5 capped by the current population, concurrency 6 and seed 42. The paper
benchmark shape takes 124 strategy calls. With N nuggets and D distinct
groups, diversity takes N + 1 + 2 × (D + sum of widths) calls before retries.
For larger idea pools, size the first synthesis level for the expected number
of groups. Each card appears in an average of `width × effective sample size /
current population` samples. The paper typically targets two to three uses
on contraction levels.

To isolate the opening effect, repeat the diversity run with `"prefill":false`,
the same seed and a fresh run ID. The seed fixes local sampling, not model
outputs. Compare several seeds. Count distinct mechanisms and inspect their
quality and objections before drawing conclusions.

Under the run’s `strategy/` directory, `nuggets.json` separates openings and
raw replies, and `ideas.json` links representatives to their original IDs.
Idea number i corresponds to `level-0-i.json` (one-based). Each node records
its inputs, card and critique. `summary.json` gives actual widths, leaf IDs
with a path to the root and retained alternatives. A path records exposure,
not endorsement. `author.md` contains the exact handoff.

Repeat an interrupted run with the same inputs and run ID. Completed Model
API responses in `strategy/calls/` are reused. A request interrupted before its
receipt was saved can run again. Hosted chats use the existing Platform
receipts. The Model API configs assume free access and report zero cost.
Token counts include strategy calls. Keep all run files private.
