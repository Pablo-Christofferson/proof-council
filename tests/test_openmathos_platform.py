import asyncio
import json

import pytest

from proofstack import BudgetSpec, RunContext
from proofstack.agents import openmathos_research as research
from proofstack.openmathos import (
    PlatformError, PlatformPending, PlatformTurns, PlatformWaiting, ToolReport,
    archive_run_sessions, compute_slot, lock_run,
)


class FakePlatform:
    def __init__(self, *, lose_ack=False):
        self.loss = lose_ack
        self.ready = False
        self.text = ""
        self.sent = 0

    async def call(self, operation, **payload):
        if operation == "session_set_archived":
            return {}
        if operation == "chat_create":
            return {"session": "one-chat"}
        if operation == "chat_say":
            assert payload["reasoning_mode"] == "standard"
            self.sent += 1
            self.text = payload["text"]
            if self.loss:
                raise PlatformError("connection broke after submit")
            return {"message_id": "our-message"}
        assert operation == "session_history"
        records = [
            {"kind": "user", "id": "older-message", "text": "old", "seq": 1},
            {"kind": "assistant", "text": "old answer", "seq": 2},
            {"kind": "turn_complete", "seq": 3},
            {"kind": "user", "id": "our-message", "text": self.text, "seq": 4},
        ]
        if self.ready:
            records.extend([
                {"kind": "assistant", "text": "tool preamble", "seq": 5},
                {"kind": "tool_call", "name": "shell_exec", "seq": 6},
                {"kind": "model_call", "input_tokens": 8, "output_tokens": 5, "seq": 7},
                {"kind": "assistant", "text": "new answer", "seq": 8},
                {"kind": "turn_complete", "seq": 9},
            ])
        records = [r for r in records if r["seq"] > (payload.get("after") or 0)]
        return {"records": records[:3], "next": records[2]["seq"] if len(records) > 3 else None}


@pytest.mark.parametrize("lose_ack", [False, True])
def test_resume_reconciles_only_the_new_turn_and_never_resubmits(tmp_path, lose_ack):
    client = FakePlatform(lose_ack=lose_ack)
    project = {"team": "t", "project": "p"}
    registry = tmp_path / "compute.sqlite3"
    turns = PlatformTurns(client, project, tmp_path / "run1", wait_seconds=0, registry=registry)
    args = ("initial", "compute", "Check the lemma", "kimi", "max")
    with pytest.raises(PlatformPending):
        asyncio.run(turns.turn(*args))
    saved = json.loads((tmp_path / "run1" / "initial.json").read_text())
    assert saved.get("message_id") == (None if lose_ack else "our-message")

    compute_slot(registry, project, "other-turn")
    with pytest.raises(PlatformPending, match="Both"):
        compute_slot(registry, project, "third-turn")
    client.ready = True
    resumed = PlatformTurns(client, project, tmp_path / "run1", wait_seconds=1, registry=registry)
    result = asyncio.run(resumed.turn(*args))
    assert result["text"] == "new answer"
    assert result["message_id"] == "our-message"
    assert result["tools"] == ["shell_exec"]
    assert result["usage"] == [{"input_tokens": 8, "output_tokens": 5}]
    assert asyncio.run(resumed.turn(*args)) == result
    assert client.sent == 1
    compute_slot(registry, project, "third-turn")
    with pytest.raises(PlatformError, match="different inputs"):
        asyncio.run(resumed.turn(*args[:2], "Different check", *args[3:]))


@pytest.mark.parametrize("failure", ["chat_create", "session_set_archived"])
def test_compute_setup_failure_releases_unsubmitted_slot(tmp_path, failure):
    class BrokenSetup(FakePlatform):
        async def call(self, operation, **payload):
            if operation == failure:
                raise PlatformError("setup failed")
            return await super().call(operation, **payload)

    client = BrokenSetup()
    project = {"team": "t", "project": "p"}
    registry = tmp_path / "compute.sqlite3"
    turns = PlatformTurns(client, project, tmp_path, wait_seconds=0, registry=registry)
    with pytest.raises(PlatformError, match="setup failed"):
        asyncio.run(turns.turn("initial", "compute", "Check the lemma", "kimi", "max"))
    assert client.sent == 0
    compute_slot(registry, project, "one")
    compute_slot(registry, project, "two")


def test_run_lock_excludes_second_coordinator_and_releases_on_exit(tmp_path):
    with lock_run(tmp_path):
        with pytest.raises(PlatformPending, match="Another coordinator"), lock_run(tmp_path):
            pytest.fail("Run lock was held by two coordinators")
    with lock_run(tmp_path):
        pass


def test_two_turns_in_the_same_role_reuse_its_hosted_chat(tmp_path):
    class StatefulPlatform:
        created = 0
        texts = []

        async def call(self, operation, **payload):
            if operation == "session_set_archived":
                self.archived = getattr(self, "archived", [])
                self.archived.append((payload["session"], payload["archived"]))
                return {}
            if operation == "chat_create":
                self.created += 1
                return {"session": "one-critic"}
            assert payload["session"] == "one-critic"
            if operation == "chat_say":
                self.texts.append(payload["text"])
                return {"message_id": str(len(self.texts))}
            index = len(self.texts)
            base = 3 * (index - 1)
            assert payload["after"] == (base or None)
            return {"records": [
                {"seq": base + 1, "kind": "user", "id": str(index), "text": self.texts[-1]},
                {"seq": base + 2, "kind": "assistant", "text": f"review {index}"},
                {"seq": base + 3, "kind": "turn_complete"},
            ]}

    client = StatefulPlatform()
    turns = PlatformTurns(client, {"team": "t", "project": "p"}, tmp_path,
                          wait_seconds=0, registry=tmp_path / "compute.sqlite3")
    for index in (1, 2):
        result = asyncio.run(turns.turn(f"round-{index}", "critic-1", f"Draft {index}", "kimi", "max"))
        assert result["text"] == f"review {index}"
    assert client.created == 1
    assert client.archived == [("one-critic", False), ("one-critic", False)]
    cleaned = asyncio.run(archive_run_sessions(turns))
    assert cleaned == [{"session": "one-critic", "archived": True}]
    assert client.archived[-1] == ("one-critic", True)
    assert json.loads((tmp_path / "session-cleanup.json").read_text())["sessions"] == cleaned


def test_stateful_kimi_critic_revisits_draft_after_independent_rejection(tmp_path):
    workflow = research.OpenMathOSResearch(RunContext.create(root_workdir=tmp_path, flat=True))
    calls = []

    async def ask(name, role, task, model=research.KIMI, *, tools=False):
        calls.append((name, role, task, model, tools))
        if role == "author":
            return "<proof>Candidate proof</proof><ready>yes</ready>"
        if name == "round-01-fresh":
            return "Missing a base case. <verdict>revise</verdict>"
        return "<verdict>accept</verdict>"

    inputs = workflow.Inputs(problem="Prove the claim.", problem_id="claim", max_rounds=2,
                             enable_literature_search=False)
    result = asyncio.run(workflow._research(inputs, ask, tmp_path, [], ToolReport(tmp_path / "report.json")))
    assert result.accepted and result.rounds == 2
    assert [call[1] for call in calls] == ["author", "critic-1", "fresh-1", "author", "critic-1", "fresh-2"]
    assert [call[3] for call in calls] == [research.KIMI, research.KIMI, research.GLM] * 2
    assert "Missing a base case" in calls[3][2]


from proofstack.agents.openmathos_research import author_tool_is_forbidden


def test_author_tool_denylist_admits_research_tools_and_blocks_excluded_delegation():
    allowed = [
        "skills_load", "mcp_connect", "web_curl", "web_fetch", "search_web", "pdf_extract",
        "shell_exec", "fs_read", "fs_edit", "platform_request", "view_image",
        "plugin-proofcouncil-delegation_proofcouncil_delegate",
        "plugin-proofcouncil-delegation_proofcouncil_job_status",
    ]
    assert all(not author_tool_is_forbidden(tool) for tool in allowed)
    forbidden = [
        "paperseek_search", "ultramath_start", "swarm_status", "delegate", "spawn_agent",
        "subagent", "create_agent", "wait_agent",
    ]
    assert all(author_tool_is_forbidden(tool) for tool in forbidden)


def test_silent_platform_model_fallback_does_not_pass_as_requested_model(tmp_path, monkeypatch):
    workflow = research.OpenMathOSResearch(RunContext.create(root_workdir=tmp_path, flat=True))
    monkeypatch.setattr(research, "load_platform_key", lambda: "unused")

    async def fallback(*args, policy, wait_seconds, on_poll):
        assert "Ultramath" in policy
        assert "PaperSeek" in policy
        return {"message_id": "message", "text": "<proof>Draft</proof>", "tools": [],
                "usage": [{"served_by": "other model", "reasoning_effort": "max"}],
                "tool_calls": [], "ultramath_signals": []}

    monkeypatch.setattr(research.PlatformTurns, "turn", fallback)
    inputs = workflow.Inputs(problem="Prove the claim.", problem_id="claim", team="t", project="p")
    with pytest.raises(PlatformError, match="did not report the requested model and effort"):
        asyncio.run(workflow.run(inputs))


def test_search_reconnects_on_poll_window_and_retains_rejected_tool_attempts(tmp_path, monkeypatch):
    context = RunContext.create(root_workdir=tmp_path, flat=True, run_budget=BudgetSpec(max_wallclock_s=18000))
    workflow = research.OpenMathOSResearch(context)
    monkeypatch.setattr(research, "load_platform_key", lambda: "unused")
    polled = []

    async def turn(self, name, role, prompt, model, effort, *, policy, wait_seconds, on_poll):
        polled.append(name)
        if name == "literature" and polled.count("literature") == 1:
            raise PlatformWaiting("the hosted turn is still running")
        text = {"literature": "Evidence", "round-01-author": "<proof>Draft</proof><ready>yes</ready>"}
        tools = ["platform_request", "search_web"] if role == "literature" else (
            ["skills_load", "mcp_connect", "plugin-proofcouncil-delegation_proofcouncil_delegate",
             "plugin-proofcouncil-delegation_proofcouncil_job_status", "search_web", "web_fetch",
             "pdf_extract", "shell_exec", "fs_read", "fs_edit"] if role == "author" else []
        )
        return {
            "message_id": name, "text": text.get(name, "<verdict>accept</verdict>"), "tools": tools,
            "usage": [{"served_by": model, "reasoning_effort": effort}], "ultramath_signals": [],
            "tool_calls": [{"name": tool, "error_code": "invalid_input" if tool == "platform_request" else None}
                           for tool in tools],
        }

    monkeypatch.setattr(research.PlatformTurns, "turn", turn)
    result = asyncio.run(workflow.run(workflow.Inputs(problem="Prove the claim.", problem_id="claim",
                                                     team="t", project="p", max_rounds=1)))
    assert result.accepted
    assert polled == ["literature", "literature", "round-01-author", "round-01-critic", "round-01-fresh"]


def test_reports_hosted_tool_results_and_ultramath_runtime_evidence(tmp_path):
    report = ToolReport(tmp_path / "tool-report.json")
    state = {"role": "compute", "session": "session-id", "model": "kimi"}
    records = [
        {"kind": "user", "seq": 1, "id": "message", "text": "Do not use Ultramath."},
        {"kind": "model_call", "seq": 2, "posted_by": 9, "served_by": "kimi"},
        {"kind": "tool_call", "seq": 3, "posted_by": 9, "name": "shell_exec", "call_id": "check"},
    ]
    report.platform_turn("turn", state, records, complete=False)
    pending = json.loads(report.path.read_text())["platform_turns"]["turn"]
    assert pending["status"] == "pending" and not pending["ultramath_signals"]
    assert pending["tool_calls"][0]["result_seq"] is None

    records.extend([
        {"kind": "tool_result", "seq": 4, "call_id": "check", "error_code": "timeout"},
        {"kind": "tool_call", "seq": 5, "name": "swarm_start", "call_id": "swarm"},
        {"kind": "ultramath_ended", "seq": 6},
        {"kind": "turn_complete", "seq": 7},
    ])
    complete = report.platform_turn("turn", state, records, complete=True)
    assert complete["tool_calls"][0]["model"] == "kimi"
    assert complete["tool_calls"][0]["result_seq"] == 4
    assert complete["tool_calls"][0]["error_code"] == "timeout"
    assert [event["seq"] for event in complete["ultramath_signals"]] == [5, 6]
    before = report.path.read_bytes()
    report.platform_turn("turn", state, records, complete=True)
    assert report.path.read_bytes() == before


@pytest.mark.parametrize("enable_council", [False, True])
def test_default_search_and_framework_tool_reporting(tmp_path, enable_council):
    workflow = research.OpenMathOSResearch(RunContext.create(root_workdir=tmp_path, flat=True))
    report = ToolReport(tmp_path / "tool-report.json")
    calls = []

    async def ask(name, role, task, model=research.KIMI, *, tools=False):
        calls.append(name)
        if role == "author":
            return "<proof>Draft</proof><ready>yes</ready><compute_agent>Check it</compute_agent><council>Review it</council>"
        return "<verdict>accept</verdict>"

    inputs = workflow.Inputs(problem="Prove the claim.", problem_id="claim", max_rounds=1,
                             enable_council=enable_council)
    result = asyncio.run(workflow._research(inputs, ask, tmp_path, [], report))
    assert result.accepted and calls[0] == "literature"
    assert "paperseek" not in calls and "enable_paperseek" not in workflow.Inputs.model_fields
    entries = json.loads(report.path.read_text())["proof_council_calls"]
    assert entries["workflow:built_in_search"]["status"] == "completed"
    compute = entries["round-01-author:compute_agent"]
    assert set(compute["timeline"]) == {"requested", "dispatched", "completed"}
    assert compute["targets"] == ["round-01-compute"]
    council = entries["round-01-author:council"]
    assert council["status"] == ("completed" if enable_council else "disabled")
    assert sum(target in calls for target in council["targets"]) == (3 if enable_council else 0)


def test_saved_incomplete_author_turn_gets_a_continuation_instead_of_blocking_resume(tmp_path):
    workflow = research.OpenMathOSResearch(RunContext.create(root_workdir=tmp_path, flat=True))
    calls = []

    async def ask(name, role, task, model=research.KIMI, *, tools=False):
        calls.append((name, role, task))
        if name == "round-01-author":
            return "The review is still running; I will continue once its result is ready."
        if name == "round-01-author-continuation":
            assert role == "author"
            assert "same conversation" in task
            return "<proof>Verified partial result</proof><ready>no</ready>"
        return "<verdict>revise</verdict>"

    inputs = workflow.Inputs(problem="Prove the claim.", problem_id="claim", max_rounds=1,
                             enable_literature_search=False)
    result = asyncio.run(workflow._research(inputs, ask, tmp_path, [], ToolReport(tmp_path / "report.json")))
    assert not result.accepted
    assert [name for name, _, _ in calls] == [
        "round-01-author", "round-01-author-continuation", "round-01-critic",
    ]
