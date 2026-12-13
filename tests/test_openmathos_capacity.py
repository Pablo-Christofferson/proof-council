import asyncio
import json

import pytest

from proofstack import BudgetSpec, RunContext
from proofstack.agents import openmathos_research as research
from proofstack.openmathos import (
    PlatformError, PlatformHTTPError, PlatformPending, PlatformTurns, PlatformWaiting, ProjectDraining,
)
from proofstack.openmathos_capacity import ProjectCapacity
from proofstack.openmathos_delegate import DelegationQueue

SCOPE = {"team": "team", "project": "workers"}


class Platform:
    def __init__(self):
        self.state = "active"
        self.sessions = {}
        self.busy = set()
        self.sent = []
        self.changes = []
        self.refusal = None
        self.lost = None
        self.extra = []

    async def call(self, operation, **args):
        await asyncio.sleep(0)
        if operation == "org_projects":
            return {"projects": [{"name": "workers", "state": self.state}]}
        assert args["project"] == "workers"
        if operation == "project_sessions":
            assert args["include_hidden"]
            if args.get("after"):
                return {"sessions": self.extra}
            return {"sessions": [{"session": s} for s in self.sessions], "next": "page2"}
        if operation in ("project_archive", "project_unarchive"):
            assert not self.busy
            self.changes.append(operation)
            self.state = "archived" if operation == "project_archive" else "active"
            if operation == self.lost:
                self.lost = None
                raise PlatformError("lost ack") if getattr(self, "transient", False) else InterruptedError()
            return {"state": self.state}
        assert self.state == "active"
        if self.refusal and operation == self.refusal.operation:
            error, self.refusal = self.refusal, None
            raise error
        if operation == "chat_create":
            key = str(len(self.sessions) + 1)
            self.sessions[key] = []
            return {"session": key}
        if operation == "session_set_archived":
            return {}
        session = args["session"]
        records = self.sessions[session]
        if operation == "chat_say":
            self.sent.append(session)
            self.busy.add(session)
            records.append(dict(kind="user", seq=len(records)+1, text=args["text"], id=args["text"][:50]))
            return {"message_id": records[-1]["id"]}
        assert operation == "session_history"
        if session in self.busy and session != getattr(self, "hold", None):
            self.busy.remove(session)
            records.append(dict(kind="model_call", seq=len(records)+1, served_by="kimi", reasoning_effort="max"))
            records.append(dict(kind="assistant", seq=len(records)+1, text="done"))
            records.append(dict(kind="turn_complete", seq=len(records)+1))
        return {"records": [r for r in records if r["seq"] > (args["after"] or 0)]}


def make_turns(client, root, run="a"):
    registry = root / "shared.sqlite3"
    capacity = ProjectCapacity(client, SCOPE, registry)
    return PlatformTurns(client, SCOPE, root / run, wait_seconds=0, registry=registry, capacity=capacity)


async def send(turns, name, role=None):
    return await turns.turn(name, role or name, "task", "kimi", "max")


def test_32_distinct_sessions_across_coordinators_and_replays(tmp_path):
    async def run():
        client = Platform()
        a, b = make_turns(client, tmp_path), make_turns(client, tmp_path, "b")
        for i in range(31):
            await send(a, f"turn-{i}")
        await send(a, "turn-0")
        await send(a, "more", "turn-0")
        assert len(client.sessions) == 31 and not client.changes
        client.hold = "32"
        with pytest.raises(PlatformWaiting):
            await send(b, "last")
        with pytest.raises(ProjectDraining):
            await send(a, "waiting", "compute")
        assert not client.changes and len(client.sessions) == 32
        client.hold = None
        await send(make_turns(client, tmp_path, "b"), "last")
        await asyncio.gather(a.capacity.maintain(), b.capacity.maintain())
        await send(a, "waiting", "compute")
        await send(a, "later", "turn-0")
        assert client.changes == ["project_archive", "project_unarchive"]
        assert client.sent.count("32") == 1
        assert client.sent[-2:] == ["33", "1"]
        data = json.loads(a.capacity.path.read_text())
        assert data["cycles"] == 1 and data["sessions"] == ["33", "1"] and not data["active"]
    asyncio.run(run())


def test_concurrent_admission_reserves_last_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectCapacity, "LIMIT", 1)
    async def run():
        client = Platform()
        client.hold = "1"
        a, b = make_turns(client, tmp_path), make_turns(client, tmp_path, "b")
        errors = await asyncio.gather(send(a, "first"), send(b, "second"), return_exceptions=True)
        assert {type(exc) for exc in errors} == {PlatformWaiting, ProjectDraining}
        assert len(client.sessions) == 1 and not client.changes
    asyncio.run(run())


def test_uncertain_submission_blocks_reset_until_reconciled(tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectCapacity, "LIMIT", 1)

    class LostAck(Platform):
        async def call(self, operation, **args):
            result = await super().call(operation, **args)
            if operation == "chat_say":
                raise PlatformError("connection lost after submission")
            return result

    async def run():
        client = LostAck()
        client.hold = "1"
        turns = make_turns(client, tmp_path)
        with pytest.raises(PlatformWaiting):
            await send(turns, "inflight")
        with pytest.raises(ProjectDraining):
            await send(make_turns(client, tmp_path, "b"), "queued")
        assert not client.changes
        client.hold = None
        resumed = make_turns(client, tmp_path)
        await send(resumed, "inflight")
        await resumed.capacity.maintain()
        assert client.sent == ["1"]
        assert client.changes == ["project_archive", "project_unarchive"]
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["chat_create", "chat_say"])
def test_limit_only_recovers_confirmed_refusal_once(tmp_path, operation):
    async def run():
        client = Platform()
        turns = make_turns(client, tmp_path)
        client.refusal = PlatformHTTPError(operation, 429, service_code="vm_limit_exceeded")
        with pytest.raises(ProjectDraining):
            await send(turns, "lost")
        client.refusal = PlatformHTTPError(operation, 429, service_code="vm_limit_exceeded")
        with pytest.raises(PlatformHTTPError):
            await send(turns, "lost")
        await send(turns, "lost")
        client.refusal = PlatformHTTPError("chat_say", 429, service_code="slow_down")
        with pytest.raises(PlatformHTTPError):
            await send(turns, "other")
        await turns.capacity.maintain()
        assert client.changes == ["project_archive", "project_unarchive"]
        assert client.sent == ["1"]
    asyncio.run(run())


@pytest.mark.parametrize("lost", ["project_archive", "project_unarchive"])
def test_resume_after_interrupted_reset(tmp_path, monkeypatch, lost):
    monkeypatch.setattr(ProjectCapacity, "LIMIT", 1)
    async def run():
        client = Platform()
        turns = make_turns(client, tmp_path)
        await send(turns, "first")
        client.lost = lost
        with pytest.raises(InterruptedError):
            await turns.capacity.maintain()
        assert client.sent == ["1"]
        resumed = make_turns(client, tmp_path)
        await send(resumed, "next")
        assert client.changes == ["project_archive", "project_unarchive"]
        assert client.sent == ["1", "2"]
    asyncio.run(run())


def test_lost_archive_ack_is_reconciled_automatically(tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectCapacity, "LIMIT", 1)
    async def run():
        client = Platform()
        turns = make_turns(client, tmp_path)
        await send(turns, "first")
        client.lost = "project_archive"
        client.transient = True
        await turns.capacity.maintain()
        assert client.changes == ["project_archive", "project_unarchive"]
        assert client.state == "active"
    asyncio.run(run())


def test_unmanaged_hidden_chat_or_external_archive_blocks_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectCapacity, "LIMIT", 1)
    async def run():
        client = Platform()
        turns = make_turns(client, tmp_path)
        await send(turns, "first")
        client.extra = [{"session": "other", "hidden": True}]
        with pytest.raises(PlatformPending, match="Unmanaged"):
            await send(turns, "next")
        client.state = "archived"
        with pytest.raises(PlatformPending, match="outside"):
            await send(turns, "next")
        assert not client.changes
    asyncio.run(run())


def test_author_yields_to_queued_worker_and_resumes(tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectCapacity, "LIMIT", 2)
    queue = DelegationQueue(tmp_path / "platform/delegation.sqlite3")
    class AuthorPlatform(Platform):
        async def call(self, operation, **args):
            result = await super().call(operation, **args)
            if operation == "chat_say" and args["session"] == "2" and self.sent.count("2") == 1:
                self.job = queue.submit("review", "check", "draft")["job_id"]
            if operation == "session_history":
                session = args["session"]
                records = result["records"]
                records[-3].update(served_by=research.GLM[0] if session == "3" else research.KIMI[0])
                if session == "2" and self.sent.count("2") == 1:
                    assert queue.get(self.job)["error"] == "project_draining"
                    records[-2]["text"] = self.job + " <project_pause/>"
                if session == "2" and self.sent.count("2") == 2:
                    assert queue.get(self.job)["state"] == "completed"
            return result

    class Workflow(research.OpenMathOSResearch):
        async def _research(self, inp, ask, root, history, report):
            await ask("start", "critic", "check")
            return await ask("draft", "author", "write")

    client = AuthorPlatform()
    monkeypatch.setattr(research, "PlatformClient", lambda key: client)
    monkeypatch.setattr(research, "load_platform_key", lambda: "unused")
    workflow = Workflow(RunContext.create(root_workdir=tmp_path, flat=True, run_budget=BudgetSpec(max_wallclock_s=30)))
    inputs = workflow.Inputs(**SCOPE, problem="problem", problem_id="test", auto_reset_project=True)
    assert asyncio.run(workflow.run(inputs)) == "done"
    assert client.sent == ["1", "2", "3", "2"]
    assert client.changes == ["project_archive", "project_unarchive"] * 2
    assert queue.get(client.job)["retry_count"] == 0
