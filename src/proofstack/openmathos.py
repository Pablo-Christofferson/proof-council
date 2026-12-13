"""Open Math OS Platform chat transport and durable turn receipts."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import json
import math
import os
from pathlib import Path
import re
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


class ProjectDraining(PlatformPending):
    """Defer new submissions, but continue polling existing turns."""


class PlatformHTTPError(PlatformError):
    def __init__(self, operation: str, status: int, *, service_code: str | None = None,
                 retry_after_s: float | None = None):
        self.operation = operation
        self.status = status
        self.service_code = service_code
        self.retry_after_s = retry_after_s
        details = []
        if service_code:
            details.append(f"code={service_code}")
        if retry_after_s is not None:
            details.append(f"retry_after_s={retry_after_s:g}")
        suffix = f" ({', '.join(details)})" if details else ""
        super().__init__(f"Open Math OS {operation} returned HTTP {status}.{suffix}")


def _safe_service_code(value) -> str | None:
    if isinstance(value, (str, int)):
        text = str(value)
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", text):
            return text
    return None


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        delay = (date - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delay) if math.isfinite(delay) and delay >= 0 else None


def _http_error(operation: str, status: int, body: bytes, headers) -> PlatformHTTPError:
    """Retain diagnostic codes, never arbitrary response text that could echo secrets."""
    code = None
    try:
        data = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        match = re.fullmatch(rb"error code:\s*([A-Za-z0-9_.:-]{1,64})\s*", body)
        code = _safe_service_code(match.group(1).decode("ascii")) if match else None
    else:
        if isinstance(data, dict):
            code = _safe_service_code(data.get("code"))
            error = data.get("error")
            if code is None and isinstance(error, dict):
                code = _safe_service_code(error.get("code")) or _safe_service_code(error.get("type"))
    return PlatformHTTPError(operation, status, service_code=code,
                             retry_after_s=_retry_after_seconds(headers.get("Retry-After")))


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
                raise _http_error(operation, response.status, response.read(65_536), response.headers)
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
    with closing(sqlite3.connect(path)) as db, db:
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

    def delegation_job(self, job: dict) -> None:
        report = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        report.setdefault("platform_turns", {})
        report.setdefault("proof_council_calls", {})
        entries = report.setdefault("delegation_jobs", {})
        previous = entries.get(job["job_id"], {})
        timeline = dict(previous.get("timeline", {}))
        timeline.setdefault(job["state"], time.time())
        entry = {
            "request": {key: job[key] for key in ("role", "task", "draft_ref", "requested_at")},
            "status": job["state"], "worker_sessions": job["worker_sessions"],
            "outcome": job.get("result"), "artifact_paths": job["artifact_paths"],
            "worker_usage": job.get("worker_usage", []), "error": job.get("error"),
            "retry_count": job["retry_count"], "next_retry_at": job["next_retry_at"],
            "archived_at": job["archived_at"], "cleanup_error": job["cleanup_error"],
            "worker_directory": job["worker_directory"], "updated_at": job["updated_at"],
            "timeline": timeline,
        }
        if entry != previous:
            entries[job["job_id"]] = entry
            save_json(self.path, report)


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


async def archive_run_sessions(turns: "PlatformTurns") -> list[dict]:
    """Best-effort terminal cleanup of primary chats owned by this run."""
    receipts = {}
    role_paths = sorted(turns.directory.glob("chat-*.json"))
    for path in role_paths:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("session"):
            receipts[state["session"]] = path

    # A clean exit saves any freshly completed pending turn before archiving.
    for path in sorted(turns.directory.glob("*.json")):
        if path.name.startswith("chat-") or path.name.endswith(".history.json"):
            continue
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or "result" in state or not state.get("submitted_at"):
            continue
        if not state.get("session") or not state.get("prompt"):
            continue
        try:
            await turns.turn(
                path.stem, state["role"], state["prompt"], state["model"], state["effort"],
                policy=state.get("policy", ""), wait_seconds=0,
            )
        except Exception:
            # Reconciliation is best effort; report archival below without inventing a result.
            pass

    outcomes = []
    for session, path in receipts.items():
        current = json.loads(path.read_text(encoding="utf-8"))
        try:
            await turns.client.call("session_set_archived", **turns.scope, session=session, archived=True)
        except Exception as error:
            current["archive_error"] = f"{type(error).__name__}: {error}"
            outcome = {"session": session, "archived": False, "error": current["archive_error"]}
        else:
            current.pop("archive_error", None)
            current["archived_at"] = time.time()
            outcome = {"session": session, "archived": True}
        save_json(path, current)
        outcomes.append(outcome)
    save_json(turns.directory / "session-cleanup.json", {"sessions": outcomes})
    return outcomes


def _matching_turn_inputs(saved: dict, expected: dict, *, completed: bool) -> bool:
    metadata = ("scope", "role", "model", "effort")
    if any(saved.get(key) != expected.get(key) for key in metadata):
        return False
    if not completed:
        return saved.get("prompt") == expected.get("prompt")
    marker = "Original mathematics problem:\n"
    # Startup/MCP instructions may be upgraded without repeating a completed
    # research turn. The mathematical assignment and supplied evidence cannot change.
    if marker in saved.get("prompt", "") and marker in expected.get("prompt", ""):
        return saved["prompt"].split(marker, 1)[1] == expected["prompt"].split(marker, 1)[1]
    return saved.get("prompt") == expected.get("prompt")


class PlatformTurns:
    def __init__(self, client: PlatformClient, scope: dict, directory: Path, *,
                 wait_seconds: float, registry: Path, poll_seconds: float = 3, capacity=None):
        self.client = client
        self.scope = scope
        self.directory = directory
        self.wait_seconds = wait_seconds
        self.registry = registry
        self.capacity = capacity
        self.poll_seconds = poll_seconds
        self.report = ToolReport(directory / "tool-report.json")

    async def _prepare_submission(self, name: str, state: dict, role_path: Path, policy: str) -> None:
        if not state.get("session"):
            if role_path.exists():
                previous = json.loads(role_path.read_text(encoding="utf-8"))
                state["session"] = previous["session"]
                state["after"] = previous.get("after")
            else:
                title = f"Proof Council {self.directory.parent.name} {state['role']}"
                chat = await self.client.call("chat_create", **self.scope, title=title)
                state["session"] = chat["session"]
                save_json(role_path, {"session": state["session"]})
            save_json(self.directory / f"{name}.json", state)

        await self.client.call("session_set_archived", **self.scope, session=state["session"], archived=False)
        self.report.platform_turn(name, state, [], complete=False)
        state["submitted_at"] = time.time()
        state["policy"] = policy
        save_json(self.directory / f"{name}.json", state)

    async def turn(self, name: str, role: str, prompt: str, model: str, effort: str, *,
                   policy: str = "", wait_seconds: float | None = None, on_poll=None) -> dict:
        path = self.directory / f"{name}.json"
        expected = {"scope": self.scope, "role": role, "prompt": prompt, "model": model, "effort": effort}
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if not _matching_turn_inputs(state, expected, completed="result" in state):
                raise PlatformError(f"Saved Platform turn {name} has different inputs.")
        else:
            state = {**expected, "marker": uuid4().hex}
            save_json(path, state)

        heavy = role == "compute"
        history_path = self.directory / f"{name}.history.json"

        async def release(*, completed=False, error=None):
            if heavy:
                compute_slot(self.registry, self.scope, state["marker"], release=True)
            if self.capacity is None:
                return
            limit = (isinstance(error, PlatformHTTPError) and error.status == 429
                     and error.service_code == "vm_limit_exceeded" and not state.get("capacity_retried"))
            if limit:
                state["capacity_retried"] = True
                save_json(path, state)
            if await self.capacity.release(state["marker"], state.get("session"), completed=completed, limit=limit):
                raise ProjectDraining("Hosted chat limit reached. Waiting for project reset.") from error

        if "result" in state:
            await release(completed=True)
            records = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else []
            return {**state["result"], **self.report.platform_turn(name, state, records, complete=True)}

        if heavy:
            compute_slot(self.registry, self.scope, state["marker"])
        role_path = self.directory / f"chat-{role}.json"
        if self.capacity is not None:
            try:
                session = state.get("session")
                if not session and role_path.exists():
                    session = json.loads(role_path.read_text(encoding="utf-8"))["session"]
                await self.capacity.admit(state["marker"], path, session, submitted="submitted_at" in state)
            except BaseException:
                if heavy and "submitted_at" not in state:
                    compute_slot(self.registry, self.scope, state["marker"], release=True)
                raise
        if "submitted_at" not in state:
            try:
                await self._prepare_submission(name, state, role_path, policy)
            except BaseException as error:
                # Only chat_say can start compute. A lost acknowledgement must retain its slot.
                await release(error=error)
                raise
            try:
                ack = await self.client.call(
                    "chat_say", **self.scope, session=state["session"], model=model, reasoning_effort=effort,
                    reasoning_mode="standard",
                    text=f"[Proof Council turn {state['marker']}]\n" + (f"{policy}\n\n" if policy else "") + prompt,
                )
            except PlatformHTTPError as error:
                if error.status in {400, 401, 403, 404, 422, 429}:
                    state.pop("submitted_at")
                    save_json(path, state)
                    await release(error=error)
                    raise
            except PlatformError:
                pass  # The request may already have reached the platform. Reconcile from history.
            else:
                state["message_id"] = ack.get("message_id")
                save_json(path, state)

        session = state["session"]
        scope = {**self.scope, "session": session}
        records = []
        cursor = state.get("after")
        deadline = time.monotonic() + (self.wait_seconds if wait_seconds is None else wait_seconds)
        while True:
            if on_poll is not None:
                await on_poll()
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
                    await release(completed=True)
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
