import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

import pytest

from proofstack.openmathos import (
    PlatformError, PlatformHTTPError, PlatformWaiting, PlatformTurns, ToolReport, _http_error,
)
from proofstack.openmathos_delegate import (
    DelegationDispatcher, DelegationHTTPServer, DelegationQueue, author_plugin_instructions,
)


class DelegatingPlatform:
    def __init__(self, *, reject_next_worker_say: int = 0, archive_failures: int = 0):
        self.created = []
        self.sent = []
        self.turns = {}
        self.archived = []
        self.operations = []
        self.reject_next_worker_say = reject_next_worker_say
        self.archive_failures = archive_failures

    async def call(self, operation, **payload):
        self.operations.append(operation)
        if operation == "chat_create":
            session = f"session-{len(self.created) + 1}"
            self.created.append({"session": session, **payload})
            return {"session": session}
        if operation == "chat_say":
            message_id = f"message-{len(self.sent) + 1}"
            if self.sent and self.reject_next_worker_say:
                self.reject_next_worker_say -= 1
                raise PlatformHTTPError(
                    operation, 429, service_code="slow_down", retry_after_s=0,
                )
            self.sent.append({"message_id": message_id, **payload})
            self.turns[payload["session"]] = {
                "text": payload["text"], "message_id": message_id,
                "model": payload["model"], "effort": payload["reasoning_effort"],
            }
            return {"message_id": message_id}
        if operation == "session_set_archived":
            if self.archive_failures and payload["archived"]:
                self.archive_failures -= 1
                raise PlatformError("temporary archive failure")
            self.archived.append({"session": payload["session"], "archived": payload["archived"]})
            return {}
        assert operation == "session_history"
        turn = self.turns[payload["session"]]
        records = [
            {"seq": 1, "kind": "user", "id": turn["message_id"], "text": turn["text"]},
            {"seq": 2, "kind": "model_call", "served_by": turn["model"],
             "reasoning_effort": turn["effort"], "input_tokens": 3, "output_tokens": 2},
        ]
        if payload["session"] != "session-1":  # The Author remains open; each worker finishes.
            records.extend([
                {"seq": 3, "kind": "assistant", "text": f"result from {payload['session']}"},
                {"seq": 4, "kind": "turn_complete"},
            ])
        return {"records": records, "next": None}


@pytest.mark.parametrize("role,model", [("compute", "kimi-max"), ("review", "glm-max")])
def test_job_finishes_while_author_turn_is_open(tmp_path, role, model):
    queue = DelegationQueue(tmp_path / "run" / "platform" / "delegation.sqlite3")
    accepted = queue.submit(role, "Check the decisive estimate", "proof.txt#round-1")
    assert accepted["state"] == "accepted" and accepted["job_id"].startswith("pcjob-")
    assert queue.submit(role, "Check the decisive estimate", "proof.txt#round-1")["job_id"] == accepted["job_id"]

    artifacts = tmp_path / "run" / "platform" / "delegation-jobs" / accepted["job_id"] / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / "check.txt").write_text("offline evidence")
    client = DelegatingPlatform()
    report = ToolReport(tmp_path / "run" / "platform" / "tool-report.json")
    dispatcher = DelegationDispatcher(
        client, {"team": "t", "project": "p"}, tmp_path / "run", queue,
        tmp_path / "compute.sqlite3", report, {"compute": ("kimi-max", "max"), "review": ("glm-max", "max")},
    )
    author = PlatformTurns(
        client, {"team": "t", "project": "p"}, tmp_path / "author", wait_seconds=0,
        registry=tmp_path / "compute.sqlite3",
    )
    with pytest.raises(PlatformWaiting):
        asyncio.run(author.turn(
            "author", "author", "Keep developing the proof", "kimi-max", "max",
            wait_seconds=0, on_poll=dispatcher.poll,
        ))

    completed = queue.get(accepted["job_id"])
    assert completed["state"] == "completed"
    assert completed["result"] == "result from session-2"
    assert completed["artifact_paths"] == [str(artifacts / "check.txt")]
    assert completed["worker_sessions"] == ["session-2"]
    assert client.sent[1]["model"] == model
    assert client.sent[1]["reasoning_mode"] == "standard"
    assert client.sent[1]["reasoning_effort"] == "max"
    assert len(client.created) == 2 and client.created[0]["session"] != client.created[1]["session"]
    assert [event for event in client.archived if event["archived"]] == [{"session": "session-2", "archived": True}]
    last_archive = max(i for i, op in enumerate(client.operations) if op == "session_set_archived")
    assert last_archive > client.operations.index("session_history")
    assert completed["archived_at"] is not None and completed["cleanup_error"] is None

    # A retry and a later coordinator poll do not create another remote turn.
    assert queue.submit(role, "Check the decisive estimate", "proof.txt#round-1")["duplicate"]
    asyncio.run(dispatcher.poll())
    assert len(client.sent) == 2
    entry = json.loads(report.path.read_text())["delegation_jobs"][accepted["job_id"]]
    assert entry["status"] == "completed"
    assert entry["worker_sessions"] == ["session-2"]
    assert entry["outcome"] == "result from session-2"
    assert set(entry["timeline"]) == {"running", "completed"}


def test_overlapping_council_polls_dispatch_a_job_only_once(tmp_path):
    class SlowPlatform(DelegatingPlatform):
        async def call(self, operation, **payload):
            if operation == "chat_create":
                await asyncio.sleep(0)
            return await super().call(operation, **payload)

    queue = DelegationQueue(tmp_path / "delegation.sqlite3")
    job = queue.submit("review", "Check the estimate", "draft")
    client = SlowPlatform()
    dispatcher = DelegationDispatcher(
        client, {"team": "t", "project": "p"}, tmp_path, queue,
        tmp_path / "compute.sqlite3", ToolReport(tmp_path / "report.json"), {"review": ("glm", "max")},
    )

    async def poll_together():
        await asyncio.gather(dispatcher.poll(), dispatcher.poll(), dispatcher.poll())

    asyncio.run(poll_together())
    assert len(client.created) == len(client.sent) == 1
    assert queue.get(job["job_id"])["worker_sessions"] == ["session-1"]


def test_concurrent_duplicate_submissions_create_only_one_job(tmp_path):
    queue = DelegationQueue(tmp_path / "delegation.sqlite3")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: queue.submit("compute", "Same bounded check", "same-draft"), range(32)
        ))
    assert len({result["job_id"] for result in results}) == 1
    assert sum(not result["duplicate"] for result in results) == 1


def test_existing_two_compute_slots_limit_queue_dispatch(tmp_path):
    from proofstack.openmathos import compute_slot

    project = {"team": "t", "project": "p"}
    registry = tmp_path / "compute.sqlite3"
    compute_slot(registry, project, "one")
    compute_slot(registry, project, "two")
    queue = DelegationQueue(tmp_path / "run" / "delegation.sqlite3")
    job = queue.submit("compute", "Third computation", "draft")
    dispatcher = DelegationDispatcher(
        DelegatingPlatform(), project, tmp_path / "run", queue, registry,
        ToolReport(tmp_path / "run" / "report.json"), {"compute": ("kimi", "max"), "review": ("glm", "max")},
    )
    asyncio.run(dispatcher.poll())
    assert queue.get(job["job_id"])["state"] == "running"
    assert not queue.get(job["job_id"])["worker_sessions"]
    assert not dispatcher.client.created


def test_author_startup_uses_loopback_endpoint_and_no_credentials():
    instructions = author_plugin_instructions("http://127.0.0.1:8765/mcp")
    assert "proofcouncil-in-turn-delegation" in instructions
    assert '"name": "proofcouncil-delegation"' in instructions
    assert '"tools": [' in instructions
    assert '"proofcouncil_delegate"' in instructions
    assert '"proofcouncil_job_status"' in instructions
    assert 'http://127.0.0.1:8765/mcp' in instructions
    assert "OPENMATHOS_PLATFORM_KEY" not in instructions
    assert "nuc_oc_" not in instructions


def test_http_server_reuses_loopback_port_after_restart(tmp_path):
    queue = DelegationQueue(tmp_path / "platform" / "delegation.sqlite3")

    async def scenario():
        first = DelegationHTTPServer(queue)
        url = await first.start()
        assert url.startswith("http://127.0.0.1:")
        await first.stop()
        second = DelegationHTTPServer(queue)
        assert await second.start() == url
        await second.stop()

    asyncio.run(scenario())
    receipt = json.loads((tmp_path / "platform" / "delegation-server.json").read_text())
    assert receipt["url"].startswith("http://127.0.0.1:")
    assert isinstance(receipt["port"], int)


def test_http_error_keeps_only_safe_code_and_retry_after():
    error = _http_error(
        "chat_say", 429,
        b'{"error":{"code":"slow_down","message":"do not echo this secret"}}',
        {"Retry-After": "7.5"},
    )
    assert error.status == 429
    assert error.service_code == "slow_down"
    assert error.retry_after_s == 7.5
    assert "slow_down" in str(error) and "7.5" in str(error)
    assert "do not echo" not in str(error)
    cloudflare = _http_error("models", 403, b"error code: 1010\n", {})
    assert cloudflare.service_code == "1010"
    assert cloudflare.retry_after_s is None


def test_429_backoff_reuses_job_and_worker_session(tmp_path, monkeypatch):
    monkeypatch.setattr("proofstack.openmathos_delegate.random.uniform", lambda _a, b: b)
    now = [1000.0]
    monkeypatch.setattr("proofstack.openmathos_delegate.time.time", lambda: now[0])
    queue = DelegationQueue(tmp_path / "run" / "delegation.sqlite3")
    job = queue.submit("review", "Check the proof once", "same-draft")
    client = DelegatingPlatform(reject_next_worker_say=1)
    report = ToolReport(tmp_path / "run" / "tool-report.json")
    dispatcher = DelegationDispatcher(
        client, {"team": "t", "project": "p"}, tmp_path / "run", queue,
        tmp_path / "compute.sqlite3", report,
        {"compute": ("kimi", "max"), "review": ("glm", "max")},
    )
    author = PlatformTurns(
        client, {"team": "t", "project": "p"}, tmp_path / "author", wait_seconds=0,
        registry=tmp_path / "compute.sqlite3",
    )

    with pytest.raises(PlatformWaiting):
        asyncio.run(author.turn(
            "author", "author", "Continue working", "kimi", "max",
            wait_seconds=0, on_poll=dispatcher.poll,
        ))
    deferred = queue.get(job["job_id"])
    assert deferred["state"] == "running"
    assert deferred["retry_count"] == 1
    assert deferred["next_retry_at"] == 1001.0
    assert deferred["worker_sessions"] == ["session-2"]
    assert "slow_down" in deferred["error"]
    assert len(client.created) == 2 and len(client.sent) == 1

    # The coordinator does not sleep or resubmit before the persisted deadline.
    asyncio.run(dispatcher.poll())
    assert len(client.created) == 2 and len(client.sent) == 1

    now[0] = 1001.0
    with pytest.raises(PlatformWaiting):
        asyncio.run(author.turn(
            "author", "author", "Continue working", "kimi", "max",
            wait_seconds=0, on_poll=dispatcher.poll,
        ))
    completed = queue.get(job["job_id"])
    assert completed["state"] == "completed"
    assert completed["retry_count"] == 1
    assert completed["next_retry_at"] is None
    assert completed["worker_sessions"] == ["session-2"]
    assert len(client.created) == 2 and len(client.sent) == 2
    entry = json.loads(report.path.read_text())["delegation_jobs"][job["job_id"]]
    assert entry["retry_count"] == 1 and entry["status"] == "completed"


def test_archive_failure_is_separate_and_retried_after_terminal_result(tmp_path):
    queue = DelegationQueue(tmp_path / "run" / "delegation.sqlite3")
    job = queue.submit("review", "Review the frozen proof", "draft")
    client = DelegatingPlatform(archive_failures=1)
    dispatcher = DelegationDispatcher(
        client, {"team": "t", "project": "p"}, tmp_path / "run", queue,
        tmp_path / "compute.sqlite3", ToolReport(tmp_path / "run" / "report.json"),
        {"compute": ("kimi", "max"), "review": ("glm", "max")},
    )
    author = PlatformTurns(
        client, {"team": "t", "project": "p"}, tmp_path / "author", wait_seconds=0,
        registry=tmp_path / "compute.sqlite3",
    )
    with pytest.raises(PlatformWaiting):
        asyncio.run(author.turn(
            "author", "author", "Keep the author open", "kimi", "max",
            wait_seconds=0, on_poll=dispatcher.poll,
        ))
    completed = queue.get(job["job_id"])
    assert completed["state"] == "completed"
    assert completed["result"] == "result from session-2"
    assert completed["archived_at"] is None
    assert "temporary archive failure" in completed["cleanup_error"]
    assert not [event for event in client.archived if event["archived"]]

    asyncio.run(dispatcher.poll())
    cleaned = queue.get(job["job_id"])
    assert cleaned["archived_at"] is not None and cleaned["cleanup_error"] is None
    assert [event for event in client.archived if event["archived"]] == [{"session": "session-2", "archived": True}]
    assert len(client.sent) == 2
