import asyncio
import json
from collections import Counter

import pytest

from proofstack import BudgetSpec, RunContext
from proofstack.agents.openmathos_research import OpenMathOSResearch
from proofstack.budget import BudgetExhausted
from proofstack.openmathos import PlatformError, ToolReport
from proofstack.registry import load_preset
from proofstack.strategy import StrategyConfig, explore, openings, partition


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_paper_schedule_and_attached_objections(tmp_path):
    calls = {}
    active = peak = 0

    async def complete(name, prompt, *, hosted, flash, prefix):
        nonlocal active, peak
        assert not flash and not prefix
        assert name not in calls
        assert "literature fixture" in prompt
        assert hosted == name.startswith("level-4-")
        calls[name] = prompt
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return f"reply[{name}]"

    cfg = StrategyConfig(mode="paper", concurrency=3)
    result = asyncio.run(explore(cfg, tmp_path, "literature fixture", complete))
    assert len(calls) == 124 and peak == 3
    assert "reply[level-4-1]" in result and "reply[level-4-1-critique]" in result
    assert "reply[level-0-" not in result
    assert result == (tmp_path / "author.md").read_text().strip()
    for level, width in enumerate([32, 16, 8, 5, 1]):
        uses = Counter()
        for i in range(1, width + 1):
            name = f"level-{level}-{i}"
            bundle = read(tmp_path / f"{name}.json")
            parents = bundle["parents"]
            uses.update(parents)
            assert len(parents) == len(set(parents)) == (5 if level else 0)
            assert bundle["card"] in calls[name + "-critique"]
            for parent in parents:
                assert parent.startswith(f"level-{level-1}-")
                child = read(tmp_path / f"{parent}.json")
                assert child["card"] in calls[name] and child["critique"] in calls[name]
                assert child["critique"] in calls[name + "-critique"]
        if level == 1:
            assert max(uses.values()) > 1
    with pytest.raises(PlatformError, match="changed"):
        asyncio.run(explore(cfg, tmp_path, "other context", complete))


@pytest.mark.parametrize("bad", ["[]", "[[1],[1,2]]", "[[1]]", "[[1,2,3]]", "[[],[1,2]]",
                                 "[[true,2]]", '[[1,"2"]]', "not JSON"])
def test_dedup_requires_an_exact_partition(bad):
    with pytest.raises(ValueError):
        partition(bad, 2)


def test_opening_assignment_and_fixed_prompt_control():
    cfg = StrategyConfig(mode="diversity", candidates=50)
    a = openings(cfg)
    assert a == openings(cfg)
    assert len(set(a[:25])) == len(set(a[25:])) == 25
    assert all(s.endswith("I would ") for s in a)
    assert a != openings(cfg.model_copy(update={"seed": 1}))
    assert openings(cfg.model_copy(update={"prefill": False})) == [None] * 50


class FakeModels:
    def __init__(self):
        self.calls = []
        self.reasoning = 0

    def __call__(self, spec):
        def run_queries(queries, **kwargs):
            messages, = queries
            self.calls.append((spec, messages))
            prompt = messages[0]["content"]
            assert "fixture literature" in prompt
            if spec["reasoning_effort"] == "none":
                assert "deepseek" in spec["model"] and spec["max_tokens"] == 256
                assert len(messages) == 2 and messages[-1]["role"] == "assistant"
                assert messages[-1]["prefix"] is True
                answer = "raw nugget " + messages[-1]["content"]
            else:
                assert "kimi" in spec["model"] and len(messages) == 1
                if "Group the numbered" in prompt:
                    answer = "[[1]]" if "Check all IDs" not in prompt else "```json\n[[2,1],[3]]\n```"
                else:
                    answer = "leaf reply"
            yield 0, messages + [{"role": "assistant", "content": answer}], {
                "cost": 0, "input_tokens": 10, "output_tokens": 3, "reasoning_tokens": self.reasoning,
            }

        return type("Client", (), {"run_queries": staticmethod(run_queries)})()


def test_diversity_through_preset_resume_and_author_continuation(tmp_path):
    models = FakeModels()
    preset = load_preset("openmathos_research")
    cfg = {"mode": "diversity", "candidates": 3, "widths": [1]}
    inp = preset.workflow_cls.Inputs(**preset.build_inputs(problem="fixture", problem_id="x",
                                                           cli_overrides={"strategy": cfg}))
    report = ToolReport(tmp_path / "platform" / "tool-report.json")
    roles = []

    async def ask(name, role, prompt, *args, **kwargs):
        roles.append(role)
        if role == "literature":
            return "fixture literature"
        if role.startswith("strategy-"):
            assert name == role and "fixture literature" in prompt
            if name == "strategy-level-1-1":
                return "Root <retain>level-0-2</retain><retain>level-0-99</retain>"
            return f"hosted {name}"
        if role == "author":
            assert "hosted strategy-level-1-1-critique" in prompt
            assert "raw nugget" not in prompt
            assert "Alternative level-0-2" in prompt and "level-0-99" not in prompt
            if name.endswith("continuation"):
                return "<proof>fixture proof</proof><ready>yes</ready>"
            return "still working"
        assert "hosted strategy" not in prompt
        return "<verdict>accept</verdict>"

    for _ in range(2):
        wf = OpenMathOSResearch(RunContext.create(root_workdir=tmp_path, flat=True, api_client_factory=models))
        result = asyncio.run(wf._research(inp, ask, tmp_path, [], report))
        assert result.accepted
        assert result.reported_input_tokens == 90
        assert result.reported_output_tokens == 27
        assert len(models.calls) == 9
    assert roles[:5] == ["literature", "strategy-level-1-1", "strategy-level-1-1-critique", "author", "author"]
    directory = tmp_path / "strategy"
    raw = read(directory / "nuggets.json")
    assert [r["prefix"] for r in raw] == openings(inp.strategy)
    assert [r["answer"] for r in raw] == ["raw nugget " + r["prefix"] for r in raw]
    ideas = read(directory / "ideas.json")
    assert ideas == [{"source_ids": [2, 1], "idea": raw[1]["answer"]},
                     {"source_ids": [3], "idea": raw[2]["answer"]}]
    for i, idea in enumerate(ideas, 1):
        req = read(directory / "calls" / f"level-0-{i}.json")["request"]
        assert idea["idea"] in req["messages"][0]["content"]
    assert len(read(directory / "level-1-1.json")["parents"]) == 2
    assert read(directory / "summary.json") == {
        "mode": "diversity", "candidates": 3, "widths": [2, 1],
        "root_ancestors": ["level-0-1", "level-0-2"], "alternatives": ["level-0-2"],
    }
    assert read(report.path)["proof_council_calls"]["workflow:strategy"]["status"] == "completed"


def test_stop_before_more_work_on_reasoning_or_budget_violation(tmp_path):
    cfg = StrategyConfig(mode="diversity", candidates=4, concurrency=1)
    for reasoning, error in [(0, BudgetExhausted), (1, PlatformError)]:
        models = FakeModels()
        models.reasoning = reasoning
        root = tmp_path / str(reasoning)
        wf = OpenMathOSResearch(RunContext.create(root_workdir=root, flat=True, api_client_factory=models,
                                                 run_budget=BudgetSpec(max_tokens=10)))
        with pytest.raises(error):
            asyncio.run(wf._strategy(cfg, None, root, "fixture literature", []))
        assert len(models.calls) == 1
        assert (root / "calls/nugget-1.json").exists()


def test_reject_invalid_tree_settings():
    for options in ({"widths": []}, {"widths": [2]}, {"widths": [0, 1]}, {"sample_size": 0},
                    {"candidates": -1}, {"concurrency": 0}, {"typo": True}):
        with pytest.raises(ValueError):
            StrategyConfig(mode="paper", **options)


def test_actual_model_api_wire_format(tmp_path, monkeypatch):
    import httpx
    import openai
    from mathagents import api_client

    requests = []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        text = "[[1]]" if len(requests) == 2 else "test response"
        return httpx.Response(200, json={
            "id": "mock", "created": 1, "model": body["model"], "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        })

    async def hosted(name, role, prompt, model):
        assert "nominate up to" not in prompt
        return "hosted reply <retain>level-0-1</retain>" if name.endswith("-1") else "critique"

    monkeypatch.setenv("OPENMATHOS_API_KEY", "offline")
    monkeypatch.setattr(api_client.APIClient, "_sleep", lambda *args: None)
    wf = OpenMathOSResearch(RunContext.create(root_workdir=tmp_path, flat=True))
    cfg = StrategyConfig(mode="diversity", candidates=1, widths=[1])
    with openai.OpenAI(api_key="offline", http_client=httpx.Client(transport=httpx.MockTransport(handle))) as sdk:
        monkeypatch.setattr(api_client, "OpenAI", lambda **kwargs: sdk)
        handoff = asyncio.run(wf._strategy(cfg, hosted, tmp_path, "fixture", []))
    assert "Alternative" not in handoff and "<retain>" not in handoff
    assert read(tmp_path / "summary.json")["alternatives"] == []
    assert len(requests) == 4
    flash, *heavy = requests
    assert flash["reasoning_effort"] == "none" and flash["top_p"] == 0.9
    assert flash["messages"][-1] == {"role": "assistant", "prefix": True, "content": openings(cfg)[0]}
    assert all(b["reasoning_effort"] == "max" and len(b["messages"]) == 1 for b in heavy)
    assert wf.tracker.counters.tokens == 28
