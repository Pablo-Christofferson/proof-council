"""A general author/critic workflow backed by Open Math OS Platform chats."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
from typing import ClassVar

from pydantic import BaseModel, Field

from proofstack.agent import Agent
from proofstack.atomic import write_text_atomic
from proofstack.openmathos import (
    PlatformClient, PlatformError, PlatformPending, PlatformTurns, PlatformWaiting, ToolReport, load_platform_key, lock_run,
)


KIMI = ("moonshotai/kimi-k3.1-pro", "max")
GLM = ("z-ai/glm-5.3", "max")
MUSE = ("meta/muse-spark-open", "high")
DEEPSEEK = ("deepseek/deepseek-v4.1-flash", "high")
DELEGATION_POLICY = (
    "Do not invoke Ultramath, swarm tools, native subagents, or other models directly. "
    "Use only the tools assigned to your Proof Council role. As Author, use the Proof Council "
    "<compute_agent> or <council> request for help when available. In other roles, pass requests "
    "back to the Author through your response. Do not use PaperSeek."
)


def _tag(text: str, name: str) -> str:
    match = re.search(rf"<{name}>\s*(.*?)\s*</{name}>", text, re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else ""


class OpenMathOSResearch(Agent):
    description: ClassVar[str] = "Run author, critics and optional research workers in Open Math OS."
    execution_mode: ClassVar[str] = "workflow"
    cache_enabled: ClassVar[bool] = False  # Platform receipts also preserve remote effects.

    class Inputs(BaseModel):
        problem: str
        problem_id: str
        team: str = ""
        project: str = ""
        max_rounds: int = Field(default=3, ge=1, le=50)
        platform_wait_seconds: float = Field(default=900, ge=0, le=3600)
        initial_compute_request: str = ""
        enable_council: bool = False
        enable_literature_search: bool = True

    class Outputs(BaseModel):
        proof_path: str
        accepted: bool
        rounds: int
        review: str
        reported_input_tokens: int
        reported_output_tokens: int
        cost_usd: float | None
        tool_report_path: str

    async def run(self, inp: Inputs) -> Outputs:
        team = inp.team or os.environ.get("OPENMATHOS_TEAM", "")
        project = inp.project or os.environ.get("OPENMATHOS_PROJECT", "")
        if not team or not project:
            raise PlatformError("Set the Open Math OS team and project in workflow inputs or the environment.")
        root = self.ctx.root_workdir
        registry = Path(os.environ.get("OPENMATHOS_COMPUTE_REGISTRY", root.parent / "openmathos-compute.sqlite3"))
        turns = PlatformTurns(PlatformClient(load_platform_key()), {"team": team, "project": project},
                              root / "platform", wait_seconds=inp.platform_wait_seconds, registry=registry)
        work = f"proofcouncil/{root.name}"
        history = []

        async def ask(name, role, task, model=KIMI, *, tools=False):
            policy = DELEGATION_POLICY
            if role == "literature":
                instructions = "Use only hosted web search and web fetch. Do not run code or spawn agents."
                policy += (
                    " For literature search, use only search_web and web_fetch. "
                    "Do not use platform_request or fs_read. Limit yourself to a few focused searches "
                    "and summarize the evidence already available if a source fails."
                )
            elif tools:
                instructions = (
                    "Use hosted tools only for the assigned task. Keep all created files in "
                    f"{work}/{name}. Use one thread, bound each command with timeout, and keep output small."
                )
            else:
                instructions = (
                    "Use the supplied text and evidence. Do not invoke tools, spawn agents, or run code. "
                    "If a computation is needed, describe the exact check for the compute worker."
                )
            while True:
                self.tracker.check()
                remaining = self.tracker.remaining_wallclock_s()
                wait = inp.platform_wait_seconds if remaining is None else min(inp.platform_wait_seconds, remaining)
                try:
                    result = await turns.turn(name, role, f"{instructions}\n\n{task}", *model,
                                              policy=policy, wait_seconds=wait)
                except PlatformWaiting:
                    if remaining is None or wait <= 0 or wait >= remaining:
                        raise
                    await self.events.emit("openmathos.poll_window_expired", {
                        "turn": name, "role": role, "seconds": wait, "action": "reconnect_same_turn",
                    })
                else:
                    break
            history.extend(result["usage"])
            self.tracker.add_tool_call(len(result["tools"]))
            for usage in result["usage"]:
                self.tracker.add_tokens((usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0))
                if isinstance(usage.get("cost_usd"), (int, float)):
                    self.tracker.add_usd(usage["cost_usd"])
            await self.events.emit("openmathos.turn", {
                "turn": name, "role": role, "message_id": result["message_id"],
                "tools": result["tools"], "usage": result["usage"], "receipt": f"platform/{name}.json",
                "tool_calls": result["tool_calls"], "ultramath_signals": result["ultramath_signals"],
            })
            if result["ultramath_signals"]:
                raise PlatformError(f"Ultramath activity was observed in {name}. See {turns.report.path}.")
            if role == "literature":
                allowed = {"search_web", "fetch_web", "web_search", "web_fetch"}
                calls = result["tool_calls"] or [{"name": name} for name in result["tools"]]
                if any(call["name"] not in allowed and call.get("error_code") != "invalid_input" for call in calls):
                    raise PlatformError(f"Literature search invoked a tool outside its assignment. See {name}.")
            elif not tools and result["tools"]:
                raise PlatformError(f"Platform role {role} invoked tools. See the {name} turn receipt.")
            if not result["text"]:
                raise PlatformError(f"Platform role {role} finished without an answer. See the {name} turn receipt.")
            last_call = result["usage"][-1] if result["usage"] else {}
            if (last_call.get("served_by"), last_call.get("reasoning_effort")) != model:
                raise PlatformError(f"Platform role {role} did not report the requested model and effort.")
            return result["text"]

        with lock_run(turns.directory):
            return await self._research(inp, ask, root, history, turns.report)

    async def _research(self, inp: Inputs, ask, root: Path, history: list[dict], report: ToolReport) -> Outputs:
        async def framework(source, tool, targets, run, *, requested_by):
            report.framework_call(source, tool, targets, "requested", requested_by=requested_by)
            report.framework_call(source, tool, targets, "dispatched", requested_by=requested_by)
            try:
                result = await run()
            except PlatformPending:
                raise
            except Exception as error:
                report.framework_call(source, tool, targets, "failed", requested_by=requested_by,
                                      error=type(error).__name__)
                raise
            report.framework_call(source, tool, targets, "completed", requested_by=requested_by)
            return result

        problem = f"Original mathematics problem:\n{inp.problem}"
        draft = review = ""
        evidence = []
        accepted = False
        platform_dir = root / "platform"
        # A resumed draft must retain the evidence already supplied to its author.
        search_checkpoint = (platform_dir / "literature.json").exists()
        legacy_draft = (platform_dir / "round-01-author.json").exists() and not search_checkpoint
        if search_checkpoint or (inp.enable_literature_search and not legacy_draft):
            evidence.append(await framework("workflow", "built_in_search", ["literature"],
                lambda: ask("literature", "literature",
                f"{problem}\nSearch for relevant mathematical literature. Cite original sources with links "
                "and explain which result or technique could help.", DEEPSEEK), requested_by="workflow"))
        if inp.initial_compute_request:
            evidence.append(await framework("workflow", "compute_agent", ["compute-initial"],
                lambda: ask("compute-initial", "compute",
                f"{problem}\nExecute this requested check and report commands, outputs, limitations, "
                f"and artifact paths:\n{inp.initial_compute_request}", tools=True), requested_by="user"))

        for round_no in range(1, inp.max_rounds + 1):
            prefix = f"round-{round_no:02}"
            answer = await ask(f"{prefix}-author", "author",
                f"{problem}\nPrevious draft:\n{draft}\nCritic feedback:\n{review}\n"
                f"Supporting evidence:\n{chr(10).join(evidence)}\n\n"
                "Develop or revise a rigorous proof. Return the full draft in <proof>...</proof> "
                "and <ready>yes</ready> only when complete. Optionally request a concrete check in "
                "<compute_agent>...</compute_agent> or independent advice in <council>...</council>.")
            draft = _tag(answer, "proof")
            if not draft:
                raise PlatformError("The author returned no <proof> draft. See the Platform turn receipt.")
            write_text_atomic(root / "proof.txt", draft + "\n")
            request = _tag(answer, "compute_agent")
            if request:
                evidence.append(await framework(f"{prefix}-author", "compute_agent", [f"{prefix}-compute"],
                    lambda: ask(f"{prefix}-compute", "compute",
                    f"{problem}\nDraft:\n{draft}\nExecute this specific check and report commands, outputs, "
                    f"limitations and artifact paths:\n{request}", tools=True), requested_by="author"))
            question = _tag(answer, "council")
            if question:
                seats = (("kimi", KIMI), ("muse", MUSE), ("glm", GLM))
                targets = [f"{prefix}-council-{seat}" for seat, _ in seats]
                if inp.enable_council:
                    async def convene_council():
                        opinions = await asyncio.gather(*(ask(target, f"council-{seat}",
                            f"{problem}\nDraft:\n{draft}\nIndependently answer this question:\n{question}", model)
                            for target, (seat, model) in zip(targets, seats)), return_exceptions=True)
                        for opinion in opinions:
                            if isinstance(opinion, BaseException):
                                raise opinion
                        return opinions

                    evidence.extend(await framework(f"{prefix}-author", "council", targets,
                        convene_council, requested_by="author"))
                else:
                    report.framework_call(f"{prefix}-author", "council", targets, "requested", requested_by="author")
                    report.framework_call(f"{prefix}-author", "council", targets, "disabled", requested_by="author")

            review_prompt = (f"{problem}\nExact draft:\n{draft}\nSupporting evidence:\n{chr(10).join(evidence)}\n"
                "Check that the proof solves the original statement and justify every material issue. "
                "Treat computations as supporting evidence. End with <verdict>accept</verdict> only "
                "if the mathematical argument is complete, otherwise <verdict>revise</verdict>.")
            critic = f"critic-{(round_no - 1) // 3 + 1}"
            review = await ask(f"{prefix}-critic", critic, review_prompt)
            if _tag(answer, "ready").lower() == "yes" and _tag(review, "verdict").lower() == "accept":
                audit = await ask(f"{prefix}-fresh", f"fresh-{round_no}", review_prompt, GLM)
                accepted = _tag(audit, "verdict").lower() == "accept"
                review = f"{review}\n\nFresh review:\n{audit}"
                if accepted:
                    break

        costs = [record.get("cost_usd") for record in history]
        return self.Outputs(
            proof_path=str(root / "proof.txt"), accepted=accepted, rounds=round_no, review=review,
            reported_input_tokens=sum(record.get("input_tokens") or 0 for record in history),
            reported_output_tokens=sum(record.get("output_tokens") or 0 for record in history),
            cost_usd=sum(costs) if costs and all(isinstance(cost, (int, float)) for cost in costs) else None,
            tool_report_path=str(report.path),
        )
