"""Open Math OS Platform chat transport and durable turn receipts."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
from uuid import uuid4

from proofstack.atomic import write_text_atomic


class PlatformError(RuntimeError):
    pass


class PlatformPending(PlatformError):
    requires_reconciliation = True


class PlatformWaiting(PlatformPending):
    """A polling window expired while the same hosted turn could still finish."""


class PlatformHTTPError(PlatformError):
    def __init__(self, operation: str, status: int):
        self.status = status
        super().__init__(f"Open Math OS {operation} returned HTTP {status}.")


def load_platform_key() -> str:
    key = os.environ.get("OPENMATHOS_PLATFORM_KEY", "").strip()
    if not key:
        path = Path.home() / ".config" / "openmathos" / "platform.key"
        if not path.is_file():
            raise PlatformError("Set OPENMATHOS_PLATFORM_KEY or configure the Open Math OS Platform key file.")
        if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise PlatformError("The Open Math OS Platform key file must have mode 0600.")
        key = path.read_text(encoding="utf-8").strip()
    if not key.startswith("nuc_oc_") or len(key) <= 7 or any(c.isspace() for c in key):
        raise PlatformError("Expected an Open Math OS Platform key.")
    return key


class PlatformClient:
    def __init__(self, key: str):
        self._key = key

    async def call(self, operation: str, **payload) -> dict:
        return await asyncio.to_thread(self._post, operation, payload)

    def _post(self, operation: str, payload: dict) -> dict:
        connection = http.client.HTTPSConnection("os.openmathmodel.org", timeout=25)
        try:
            connection.request("POST", f"/v1/{operation}", json.dumps(payload), {
                "Authorization": f"Bearer {self._key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "ProofCouncil/0.1",
            })
            response = connection.getresponse()
            if response.status != 200:
                raise PlatformHTTPError(operation, response.status)
            data = json.load(response)
        except (OSError, http.client.HTTPException, ValueError):
            raise PlatformError(f"Open Math OS {operation} did not return a usable response.") from None
        finally:
            connection.close()
        if not isinstance(data, dict):
            raise PlatformError(f"Open Math OS {operation} returned unexpected JSON.")
        return data


@contextmanager
def lock_run(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "coordinator.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise PlatformPending("Another coordinator is using this run directory.") from None
        yield


def compute_slot(path: Path, project: dict, owner: str, *, release: bool = False) -> None:
    """Keep a slot claimed while its remote turn may still be running."""
    path.parent.mkdir(parents=True, exist_ok=True)
    scope = (project["team"], project["project"])
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS compute (team TEXT, project TEXT, owner TEXT, "
                   "PRIMARY KEY (team, project, owner))")
        db.execute("BEGIN IMMEDIATE")
        if release:
            db.execute("DELETE FROM compute WHERE team = ? AND project = ? AND owner = ?", (*scope, owner))
            return
        owners = db.execute("SELECT owner FROM compute WHERE team = ? AND project = ?", scope).fetchall()
        if (owner,) in owners:
            return
        if len(owners) >= 2:
            raise PlatformPending("Both Open Math OS project compute slots are occupied. Resume when one frees up.")
        db.execute("INSERT INTO compute VALUES (?, ?, ?)", (*scope, owner))


def save_json(path: Path, data) -> None:
    write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


class ToolReport:
    """An atomic, resume-safe view of tool activity observed by the coordinator."""

    def __init__(self, path: Path):
        self.path = path

    def _record(self, category: str, key: str, entry: dict, *, state: str | None = None) -> None:
        report = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {
            "platform_turns": {}, "proof_council_calls": {},
        }
        entries = report[category]
        previous = entries.get(key)
        if state is not None:
            timeline = (previous or {}).get("timeline", {})
            if state in timeline:
                return
            entry = {**entry, "timeline": {**timeline, state: time.time()}}
        if previous != entry:
            entries[key] = entry
            save_json(self.path, report)

    def framework_call(self, source: str, tool: str, targets: list[str], state: str,
                       *, requested_by: str, error: str | None = None) -> None:
        self._record("proof_council_calls", f"{source}:{tool}", {
            "source": source, "tool": tool, "targets": targets, "requested_by": requested_by,
            "status": state, "error": error,
        }, state=state)

    def platform_turn(self, name: str, state: dict, records: list[dict], *, complete: bool) -> dict:
        activity = _tool_activity(records)
        self._record("platform_turns", name, {
            "role": state["role"], "session": state.get("session"),
            "message_id": state.get("message_id") or (records[0].get("id") if records else None),
            "requested_model": state["model"], "requested_reasoning_mode": "standard",
            "status": "complete" if complete else "pending",
            "history": f"{name}.history.json" if complete and records else None,
            **activity,
        })
        return activity


def _tool_activity(records: list[dict]) -> dict:
    calls = []
    model_by_agent = {}
    signals = []
    results = {record["call_id"]: record for record in records
               if record["kind"] == "tool_result" and record.get("call_id") is not None}
    for record in records:
        kind = record["kind"]
        actor = record.get("posted_by")
        name = str(record.get("name") or "")
        if kind == "model_call":
            model_by_agent[actor] = record.get("served_by")
        if kind == "tool_call":
            result = results.get(record.get("call_id"))
            calls.append({
                "name": name, "call_id": record.get("call_id"), "seq": record.get("seq"),
                "at_ms": record.get("at_ms"), "actor": actor, "model": model_by_agent.get(actor),
                "result_seq": result.get("seq") if result else None,
                "error_code": result.get("error_code") if result else None,
            })
        mode = record.get("reasoning_mode")
        if kind == "user" and isinstance(record.get("settings"), dict):
            mode = record["settings"].get("reasoning_mode")
        if (kind.startswith(("ultramath_", "swarm_")) or mode == "ultramath"
                or kind == "tool_call" and name.startswith(("ultramath", "swarm_"))):
            signals.append({"kind": kind, "seq": record.get("seq"), "tool": name or None,
                            "reasoning_mode": mode, "call_id": record.get("call_id")})
    return {"tool_calls": calls, "ultramath_signals": signals}


class PlatformTurns:
    def __init__(self, client: PlatformClient, scope: dict, directory: Path, *,
                 wait_seconds: float, registry: Path, poll_seconds: float = 3):
        self.client = client
        self.scope = scope
        self.directory = directory
        self.wait_seconds = wait_seconds
        self.registry = registry
        self.poll_seconds = poll_seconds
        self.report = ToolReport(directory / "tool-report.json")

    async def turn(self, name: str, role: str, prompt: str, model: str, effort: str, *,
                   policy: str = "", wait_seconds: float | None = None) -> dict:
        path = self.directory / f"{name}.json"
        expected = {"scope": self.scope, "role": role, "prompt": prompt, "model": model, "effort": effort}
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if any(state[key] != value for key, value in expected.items()):
                raise PlatformError(f"Saved Platform turn {name} has different inputs.")
        else:
            state = {**expected, "marker": uuid4().hex}
            save_json(path, state)

        heavy = role == "compute"
        history_path = self.directory / f"{name}.history.json"
        if "result" in state:
            if heavy:
                compute_slot(self.registry, self.scope, state["marker"], release=True)
            records = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else []
            return {**state["result"], **self.report.platform_turn(name, state, records, complete=True)}

        session = state.get("session")
        role_path = self.directory / f"chat-{role}.json"
        if not session:
            if role_path.exists():
                previous = json.loads(role_path.read_text(encoding="utf-8"))
                session = previous["session"]
                state["after"] = previous.get("after")
            else:
                chat = await self.client.call("chat_create", **self.scope, title=f"Proof Council {self.directory.parent.name} {role}")
                session = chat["session"]
                save_json(role_path, {"session": session})
            state["session"] = session
            save_json(path, state)
        scope = {**self.scope, "session": session}

        if heavy:
            compute_slot(self.registry, self.scope, state["marker"])
        if "submitted_at" not in state:
            self.report.platform_turn(name, state, [], complete=False)
            state["submitted_at"] = time.time()
            state["policy"] = policy
            save_json(path, state)
            try:
                ack = await self.client.call(
                    "chat_say", **scope, model=model, reasoning_effort=effort,
                    reasoning_mode="standard",
                    text=f"[Proof Council turn {state['marker']}]\n" + (f"{policy}\n\n" if policy else "") + prompt,
                )
            except PlatformHTTPError as error:
                if error.status in {400, 401, 403, 404, 422, 429}:
                    state.pop("submitted_at")
                    save_json(path, state)
                    if heavy:
                        compute_slot(self.registry, self.scope, state["marker"], release=True)
                    raise
            except PlatformError:
                pass  # The request may already have reached the platform. Reconcile from history.
            else:
                state["message_id"] = ack.get("message_id")
                save_json(path, state)

        records = []
        cursor = state.get("after")
        deadline = time.monotonic() + (self.wait_seconds if wait_seconds is None else wait_seconds)
        while True:
            try:
                page = await self.client.call("session_history", **scope, after=cursor, limit=200)
            except PlatformError:
                if time.monotonic() >= deadline:
                    raise PlatformWaiting(f"Platform turn {name} could not be reconciled. Resume the same run.") from None
            else:
                records.extend(record for record in page["records"] if cursor is None or record["seq"] > cursor)
                if records:
                    cursor = records[-1]["seq"]
                result = read_turn(records, state["marker"], state.get("message_id"), include_pending=True)
                if result is not None and result["complete"]:
                    result.pop("complete")
                    turn_records = result.pop("records")
                    save_json(history_path, turn_records)
                    state["result"] = result
                    save_json(path, state)
                    save_json(role_path, {"session": session, "after": turn_records[-1]["seq"]})
                    if heavy:
                        compute_slot(self.registry, self.scope, state["marker"], release=True)
                    return {**result, **self.report.platform_turn(name, state, turn_records, complete=True)}
                if result is not None:
                    self.report.platform_turn(name, state, result["records"], complete=False)
                if page.get("next") is not None and page["records"]:
                    continue
            if time.monotonic() >= deadline:
                raise PlatformWaiting(f"Platform turn {name} is pending or its submission is uncertain. Resume the same run.")
            await asyncio.sleep(min(self.poll_seconds, max(0, deadline - time.monotonic())))


def read_turn(records: list[dict], marker: str, message_id: str | None, *, include_pending: bool = False) -> dict | None:
    selected = []
    user_id = None
    for record in records:
        kind = record["kind"]
        if kind == "user":
            if selected:
                raise PlatformPending("A second user message interrupted the tracked turn. Inspect the project chat.")
            if (message_id is not None and record.get("id") == message_id
                    or record.get("text", "").startswith(f"[Proof Council turn {marker}]")):
                user_id = record.get("id")
                selected.append(record)
        elif selected:
            selected.append(record)
            if kind == "turn_complete":
                messages = [item["text"] for item in selected
                            if item["kind"] == "assistant" and item.get("text", "").strip()]
                result = {
                    "message_id": user_id,
                    "text": messages[-1] if messages else "",
                    "tools": [item.get("name") for item in selected if item["kind"] == "tool_call"],
                    "usage": [{key: item[key] for key in (
                        "served_by", "reasoning_effort", "input_tokens", "output_tokens",
                        "reasoning_tokens", "cost_usd", "duration_ms",
                    ) if key in item} for item in selected if item["kind"] == "model_call"],
                    "records": selected,
                }
                return {**result, "complete": True} if include_pending else result
    if selected and include_pending:
        return {"records": selected, "complete": False}
    return None
