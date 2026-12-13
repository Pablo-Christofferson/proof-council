"""One round of strategy exploration, following arXiv:2609.15983 §4.1 and Appendix A."""

from __future__ import annotations

import asyncio
import json
import random
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StrictInt, TypeAdapter, model_validator

from proofstack.atomic import write_text_atomic
from proofstack.openmathos import PlatformError, save_json


class StrategyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["paper", "diversity"]
    candidates: int = Field(default=32, ge=1, le=512)
    widths: list[PositiveInt] = Field(default=[16, 8, 5, 1], min_length=1, max_length=16)
    sample_size: int = Field(default=5, ge=1)
    concurrency: int = Field(default=6, ge=1, le=32)
    seed: int = 42
    prefill: bool = True
    hosted_workers: bool = False

    @model_validator(mode="after")
    def check_widths(self):
        if self.widths[-1] != 1 or any(w > 512 for w in self.widths):
            raise ValueError("Synthesis widths must be at most 512 and end in one root.")
        return self


# A trailing assistant message steers the next answer. Literal continuation is unverified.
OPENINGS = (
    "exploit a symmetry", "use an invariant", "distinguish cases", "decompose the problem",
    "find an extremal example", "search for a recurrence", "use modular arithmetic",
    "exploit a product structure", "relax a constraint", "exploit a sparse representation",
    "test a boundary case", "look for a dual formulation", "use a counting argument",
    "reverse the construction", "choose better coordinates", "track equality cases",
    "use a probabilistic argument", "induct on a new parameter", "compare two scales",
    "find a monotone quantity", "pass to a limit", "construct an auxiliary function",
    "identify a local obstruction", "reduce to a finite model", "use a geometric interpretation",
)


def openings(cfg):
    if not cfg.prefill:
        return [None] * cfg.candidates
    rng = random.Random(cfg.seed)
    stems = []
    while len(stems) < cfg.candidates:
        stems.extend(rng.sample(OPENINGS, len(OPENINGS)))
    return [f"Approach: To {stem}, I would " for stem in stems[:cfg.candidates]]


NUGGET = """Give one small, concrete mathematical idea in one or two sentences.
Name the object and a move to try. Stop before outlining a strategy or proof."""

DEDUP = """Group the numbered ideas by mathematical mechanism. Merge only genuine duplicates.
Keep different reductions, hypotheses, scales or obstructions separate, even if unpopular.
Preserve every idea, including doubtful ones. Put the clearest representative first in each
group. Return only a JSON array of nonempty arrays of integer IDs, each ID exactly once."""

CARD = """Write one concise strategy card in these sections.
Target — restate the exact claim and assumptions.
Route — one primary mechanism and reduction, with up to two distinct alternatives.
Evidence — separate established facts from heuristics and check cited hypotheses.
Obligations — identify risky lemmas, the first hard obstruction and unresolved objections.
Test — specify a cheap falsifiable check and what to do for either outcome.
Readiness — give the next concrete task and flag any fatal gap as blocking.
Aim for 300 words. Leave proof construction to the author."""

ATTACK = """Act as an independent falsifier. Attack the primary route, then the backups.
Check boundary cases, circular dependencies, hidden assumptions, cited hypotheses,
target drift and objections lost in synthesis. Give a verdict per route (survives, repair,
reject, or falsified), specific objections, cheap decisive tests and minimal weakenings.
Carry forward unresolved blockers. Require a valid contradiction or reproducible witness
for falsification. A failed search proves nothing. Keep the report under 250 words."""

MERGE = """Construct a new card from these sampled card and critique pairs. Recombine
compatible partial results. Prefer a concrete repairable route, retaining a useful
minority alternative when warranted. Never vote or simply rank. For every serious
objection, repair or weaken the claim, discard it, rebut with a mathematical reason,
or preserve the objection explicitly. Keep both outcomes of conditional tests."""

SHORTLIST = """If a distinct, viable approach in the sample would help the author,
nominate up to two input IDs at the end, one per <retain>level-N-I</retain> tag.
Omit this if all remaining approaches are redundant or refuted."""


def partition(response: str, count: int) -> list[list[int]]:
    raw = response.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
    groups = TypeAdapter(list[Annotated[list[StrictInt], Field(min_length=1)]]).validate_json(raw)
    if sorted(i for group in groups for i in group) != list(range(1, count + 1)):
        raise ValueError("Expected each nugget ID exactly once.")
    return groups


async def explore(cfg: StrategyConfig, directory: Path, context: str, complete) -> str:
    """complete(name, prompt, *, flash, prefix, hosted) supplies isolated, resumable turns."""
    manifest = {"config": cfg.model_dump(), "context": context}
    path = directory / "manifest.json"
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != manifest:
        raise PlatformError("Strategy inputs changed. Use a new run ID.")
    save_json(path, manifest)
    rng = random.Random(cfg.seed)
    retained = []

    async def ask(name, task, *, flash=False, prefix=None, hosted=False):
        return await complete(name, f"{context}\n\n{task}", flash=flash, prefix=prefix,
                              hosted=hosted or (cfg.hosted_workers and not flash))

    async def batch(jobs):
        # Drain in-flight calls on a sibling failure so their receipts survive a resume.
        results = []
        jobs = enumerate(jobs)
        failures = []

        async def worker():
            while not failures:
                item = next(jobs, None)
                if item is None:
                    break
                index, job = item
                try:
                    results.append((index, await job))
                except Exception as exc:
                    failures.append(exc)

        await asyncio.gather(*(worker() for _ in range(cfg.concurrency)))
        if failures:
            raise failures[0]
        return [result for _, result in sorted(results)]

    if cfg.mode == "diversity":
        assigned = openings(cfg)
        nuggets = await batch(ask(f"nugget-{i}", NUGGET, flash=True, prefix=p)
                              for i, p in enumerate(assigned, 1))
        records = [{"id": i, "prefix": p, "answer": text}
                   for i, (p, text) in enumerate(zip(assigned, nuggets), 1)]
        save_json(directory / "nuggets.json", records)
        numbered = {r["id"]: r["answer"] for r in records}
        task = f"{DEDUP}\n{json.dumps(numbered, ensure_ascii=False)}"
        response = await ask("dedup", task)
        try:
            groups = partition(response, len(records))
        except ValueError:
            corrected = await ask("dedup-retry", task + f"\nCheck all IDs from 1 through {len(records)}.")
            groups = partition(corrected, len(records))
        ideas = [{"source_ids": group, "idea": numbered[group[0]]} for group in groups]
        save_json(directory / "ideas.json", ideas)
        starts = [f"Develop this idea as the primary route. Identify any flaw honestly.\n{i['idea']}"
                  for i in ideas]
    else:
        starts = ["Develop an independent mathematical approach."] * cfg.candidates

    async def node(level, index, task, children):
        name = f"level-{level}-{index}"
        is_root = level == len(cfg.widths)
        shortlist = is_root and cfg.mode == "diversity"
        instructions = f"{task}\n\n{CARD}"
        if shortlist and len(children) > 1:
            instructions += f"\n{SHORTLIST}"
        card = await ask(name, instructions, hosted=is_root)
        if shortlist:
            nominated = re.findall(r"<retain>\s*(level-\d+-\d+)\s*</retain>", card)
            if len(children) > 1:
                retained.extend([child for child in children if child["id"] in nominated][:2])
            card = re.sub(r"<retain>.*?</retain>", "", card).strip()
            if not card:
                raise PlatformError("Strategy synthesis returned only nominations.")
        inherited = {c["id"]: c["critique"] for c in children}
        critique = await ask(f"{name}-critique",
            f"{ATTACK}\nCard:\n{card}\nInherited objections:\n{json.dumps(inherited, ensure_ascii=False)}",
            hosted=is_root)
        result = {"id": name, "parents": list(inherited), "card": card, "critique": critique}
        save_json(directory / f"{name}.json", result)
        return result

    pool = await batch(node(0, i, start, []) for i, start in enumerate(starts, 1))
    ancestry = {item["id"]: {item["id"]} for item in pool}
    for level, width in enumerate(cfg.widths, 1):
        samples = [rng.sample(pool, min(cfg.sample_size, len(pool))) for _ in range(width)]
        pool = await batch(node(level, i, f"{MERGE}\n{json.dumps(group, ensure_ascii=False)}", group)
                           for i, group in enumerate(samples, 1))
        ancestry = {item["id"]: set().union(*(ancestry[p] for p in item["parents"])) for item in pool}

    root = pool[0]
    save_json(directory / "summary.json", {
        "mode": cfg.mode, "candidates": cfg.candidates, "widths": [len(starts), *cfg.widths],
        "root_ancestors": sorted(ancestry[root["id"]]),
        "alternatives": [c["id"] for c in retained],
    })
    handoff = ("Exploratory strategy, unverified. Check all claims independently.\n"
               f"{root['card']}\n\nIndependent falsification report:\n{root['critique']}")
    for option in retained:
        handoff += (f"\n\nAlternative {option['id']} (unverified)\n{option['card']}\n"
                    f"Independent falsification report:\n{option['critique']}")
    write_text_atomic(directory / "author.md", handoff + "\n")
    return handoff
