"""In-turn delegation queue and coordinator dispatch for Open Math OS chats."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import random
import re
import socket
import sqlite3
import time
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
import uvicorn

from proofstack.openmathos import (
    PlatformError, PlatformHTTPError, PlatformPending, PlatformTurns, ProjectDraining, ToolReport, save_json,
)


class DelegationQueue:
    """A small SQLite queue shared by an Author's MCP child and its coordinator."""

    MAX_429_RETRIES = 6

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS delegation_jobs (
                    job_id TEXT PRIMARY KEY,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    role TEXT NOT NULL CHECK (role IN ('compute', 'review')),
                    task TEXT NOT NULL,
                    draft_ref TEXT NOT NULL,
                    state TEXT NOT NULL,
                    requested_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    worker_directory TEXT,
                    worker_sessions TEXT NOT NULL DEFAULT '[]',
                    result TEXT,
                    artifact_paths TEXT NOT NULL DEFAULT '[]',
                    worker_usage TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL,
                    archived_at REAL,
                    cleanup_error TEXT
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(delegation_jobs)")}
            if "retry_count" not in columns:
                db.execute("ALTER TABLE delegation_jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
            if "next_retry_at" not in columns:
                db.execute("ALTER TABLE delegation_jobs ADD COLUMN next_retry_at REAL")
            if "archived_at" not in columns:
                db.execute("ALTER TABLE delegation_jobs ADD COLUMN archived_at REAL")
            if "cleanup_error" not in columns:
                db.execute("ALTER TABLE delegation_jobs ADD COLUMN cleanup_error TEXT")

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            yield db

    @staticmethod
    def _validate(role: str, task: str, draft_ref: str) -> None:
        if role not in {"compute", "review"}:
            raise ValueError("role must be 'compute' or 'review'")
        if not task.strip() or len(task) > 100_000:
            raise ValueError("task must contain 1 to 100000 characters")
        if len(draft_ref) > 100_000:
            raise ValueError("draft_ref exceeds 100000 characters")

    def submit(self, role: str, task: str, draft_ref: str) -> dict:
        self._validate(role, task, draft_ref)
        key = hashlib.sha256(json.dumps(
            [role, task, draft_ref], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM delegation_jobs WHERE dedupe_key = ?", (key,)
            ).fetchone()
            if existing is None:
                job_id = f"pcjob-{uuid4().hex}"
                db.execute(
                    "INSERT INTO delegation_jobs (job_id, dedupe_key, role, task, draft_ref, state, "
                    "requested_at, updated_at) VALUES (?, ?, ?, ?, ?, 'accepted', ?, ?)",
                    (job_id, key, role, task, draft_ref, now, now),
                )
            else:
                job_id = existing["job_id"]
            row = db.execute("SELECT * FROM delegation_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._public(row, duplicate=existing is not None)

    def get(self, job_id: str) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT * FROM delegation_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown Proof Council job: {job_id}")
        return self._public(row)

    def pending(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM delegation_jobs WHERE state IN ('accepted', 'running') "
                "ORDER BY requested_at, job_id"
            ).fetchall()
        return [self._public(row) for row in rows]

    def cleanup_pending(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM delegation_jobs WHERE state IN ('completed', 'failed') "
                "AND archived_at IS NULL AND worker_sessions != '[]' ORDER BY updated_at, job_id"
            ).fetchall()
        return [self._public(row) for row in rows]

    def mark_archived(self, job_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE delegation_jobs SET archived_at = ?, cleanup_error = NULL, updated_at = ? WHERE job_id = ?",
                (time.time(), time.time(), job_id),
            )

    def cleanup_failed(self, job_id: str, error: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE delegation_jobs SET cleanup_error = ?, updated_at = ? WHERE job_id = ?",
                (error, time.time(), job_id),
            )

    def start(self, job_id: str, worker_directory: Path) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE delegation_jobs SET state = 'running', worker_directory = ?, next_retry_at = NULL, "
                "error = CASE WHEN error = 'project_draining' THEN NULL ELSE error END, "
                "updated_at = ? WHERE job_id = ? AND state IN ('accepted', 'running')",
                (str(worker_directory), time.time(), job_id),
            )

    def record_session(self, job_id: str, session: str) -> None:
        job = self.get(job_id)
        sessions = job["worker_sessions"]
        if session not in sessions:
            sessions.append(session)
            with self._connect() as db:
                db.execute(
                    "UPDATE delegation_jobs SET worker_sessions = ?, updated_at = ? WHERE job_id = ?",
                    (json.dumps(sessions), time.time(), job_id),
                )

    def wait_for_reset(self, job_id: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE delegation_jobs SET error = 'project_draining', updated_at = ? WHERE job_id = ?",
                       (time.time(), job_id))

    def complete(self, job_id: str, result: str, artifact_paths: list[str], worker_usage: list[dict]) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE delegation_jobs SET state = 'completed', result = ?, artifact_paths = ?, "
                "worker_usage = ?, error = NULL, next_retry_at = NULL, updated_at = ? WHERE job_id = ?",
                (result, json.dumps(artifact_paths), json.dumps(worker_usage), time.time(), job_id),
            )

    def defer_429(self, job_id: str, error: str, retry_at: float) -> bool:
        """Schedule another attempt, or report False after the retry allowance is exhausted."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(
                "SELECT retry_count FROM delegation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
            if count >= self.MAX_429_RETRIES:
                db.execute(
                    "UPDATE delegation_jobs SET state = 'failed', error = ?, next_retry_at = NULL, "
                    "updated_at = ? WHERE job_id = ?",
                    (f"{error}; retry allowance exhausted after {count} retries", time.time(), job_id),
                )
                return False
            db.execute(
                "UPDATE delegation_jobs SET state = 'running', error = ?, retry_count = ?, "
                "next_retry_at = ?, updated_at = ? WHERE job_id = ?",
                (error, count + 1, retry_at, time.time(), job_id),
            )
            return True

    def fail(self, job_id: str, error: str) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE delegation_jobs SET state = 'failed', error = ?, next_retry_at = NULL, "
                "updated_at = ? WHERE job_id = ?",
                (error, time.time(), job_id),
            )

    @staticmethod
    def _public(row: sqlite3.Row, *, duplicate: bool = False) -> dict:
        state = row["state"]
        result = {
            "job_id": row["job_id"], "role": row["role"], "state": state,
            "task": row["task"], "draft_ref": row["draft_ref"],
            "requested_at": row["requested_at"], "updated_at": row["updated_at"],
            "worker_directory": row["worker_directory"],
            "worker_sessions": json.loads(row["worker_sessions"]),
            "artifact_paths": json.loads(row["artifact_paths"]),
            "retry_count": row["retry_count"], "next_retry_at": row["next_retry_at"],
            "archived_at": row["archived_at"], "cleanup_error": row["cleanup_error"],
            "duplicate": duplicate,
        }
        if state == "completed":
            result["result"] = row["result"]
            result["worker_usage"] = json.loads(row["worker_usage"])
        if row["error"] is not None:
            result["error"] = row["error"]
        return result


def build_server(queue_path: Path, *, host: str = "127.0.0.1", port: int = 8000,
                 http: bool = False) -> FastMCP:
    """Expose only queue operations; this server never loads the Platform key."""
    queue = DelegationQueue(queue_path)
    options = {"stateless_http": True, "json_response": True, "host": host, "port": port} if http else {}
    mcp = FastMCP("proofcouncil-delegation", **options)

    @mcp.tool(name="proofcouncil_delegate")
    def proofcouncil_delegate(role: str, task: str, draft_ref: str) -> dict:
        """Accept a compute or independent-review job and return its job ID immediately.

        Identical role/task/draft_ref arguments are idempotent and return the existing job.
        Use proofcouncil_job_status to retrieve state, results and artifact paths.
        """
        return queue.submit(role, task, draft_ref)

    @mcp.tool(name="proofcouncil_job_status")
    def proofcouncil_job_status(job_id: str) -> dict:
        """Return a delegation job's state, worker sessions, result and artifact paths when ready."""
        return queue.get(job_id)

    return mcp


class _Server(uvicorn.Server):
    def capture_signals(self):
        return nullcontext()


class DelegationHTTPServer:
    """A coordinator-owned, loopback-only MCP endpoint with a resumable port."""

    def __init__(self, queue: DelegationQueue):
        self.queue = queue
        self.receipt = queue.path.parent / "delegation-server.json"
        self.socket = None
        self.server = None
        self.task = None
        self.url = ""

    async def start(self) -> str:
        saved = json.loads(self.receipt.read_text(encoding="utf-8")) if self.receipt.exists() else {}
        for port in (saved.get("port"), 0):
            sock = socket.socket()
            try:
                sock.bind(("127.0.0.1", port if isinstance(port, int) else 0))
                sock.listen()
            except OSError:
                sock.close()
                if port == 0:
                    raise
                continue
            actual_port = sock.getsockname()[1]
            mcp = build_server(self.queue.path, host="127.0.0.1", port=actual_port, http=True)
            self.server = _Server(uvicorn.Config(
                mcp.streamable_http_app(), log_level="warning", access_log=False,
                timeout_graceful_shutdown=5,
            ))
            self.socket = sock
            self.task = asyncio.create_task(self.server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not self.server.started:
                        if self.task.done():
                            await self.task
                        await asyncio.sleep(0.01)
            except BaseException:
                await self.stop()
                raise
            self.url = f"http://127.0.0.1:{actual_port}/mcp"
            save_json(self.receipt, {"url": self.url, "port": actual_port})
            return self.url
        raise PlatformError("Could not allocate a loopback delegation MCP port")

    async def stop(self) -> None:
        task = self.task
        if self.server is not None:
            self.server.should_exit = True
        if task is not None:
            await asyncio.wait_for(task, timeout=10)
        if self.socket is not None:
            self.socket.close()
        self.task = self.socket = self.server = None


class DelegationDispatcher:
    """Drive queued workers without waiting for the Author's hosted turn to finish."""

    def __init__(self, client, scope: dict, run_root: Path, queue: DelegationQueue,
                 registry: Path, report: ToolReport, models: dict[str, tuple[str, str]],
                 *, poll_seconds: float = 0, capacity=None):
        self.client = client
        self.scope = scope
        self.run_root = run_root
        self.queue = queue
        self.registry = registry
        self.report = report
        self.models = models
        self.poll_seconds = poll_seconds
        self.capacity = capacity
        self._poll_lock = asyncio.Lock()

    def _worker_directory(self, job_id: str) -> Path:
        if not re.fullmatch(r"pcjob-[0-9a-f]{32}", job_id):
            raise ValueError("Invalid job ID")
        return self.run_root / "platform" / "delegation-jobs" / job_id

    def _record_session(self, job: dict) -> None:
        if not job.get("worker_directory"):
            return
        receipt = Path(job["worker_directory"]) / "worker.json"
        if receipt.exists():
            state = json.loads(receipt.read_text(encoding="utf-8"))
            if state.get("session"):
                self.queue.record_session(job["job_id"], state["session"])

    async def poll(self) -> None:
        # Concurrent council turns share one dispatcher and the same worker receipts.
        if self._poll_lock.locked():
            return
        async with self._poll_lock:
            await self._dispatch_pending()
            await self.archive_completed_workers()
            if self.capacity:
                await self.capacity.maintain()

    async def _dispatch_pending(self) -> None:
        for job in self.queue.pending():
            job_id = job["job_id"]
            if job["next_retry_at"] is not None and job["next_retry_at"] > time.time():
                self.report.delegation_job(job)
                continue
            worker_directory = self._worker_directory(job_id)
            self.queue.start(job_id, worker_directory)
            self._record_session({**job, "worker_directory": str(worker_directory)})
            self.report.delegation_job(self.queue.get(job_id))
            role = job["role"]
            model, effort = self.models[role]
            artifacts = worker_directory / "artifacts"
            prompt = (
                f"Proof Council delegated {role} job {job_id}.\n"
                "Work only on this focused assignment. Do not delegate further, invoke Ultramath, "
                "or use PaperSeek. Return a concrete result and its limitations.\n"
                f"Task:\n{job['task']}\n\nDraft/reference:\n{job['draft_ref']}\n"
            )
            if role == "compute":
                prompt += (
                    f"\nUse bounded commands and put every created artifact in {artifacts}. "
                    "Report commands, outputs and artifact paths.\n"
                )
                policy = "Compute worker: use one standard-chat turn and preserve all artifacts in the assigned directory."
            else:
                prompt += (
                    f"\nIndependently review the supplied argument. You may read the draft and {artifacts}, "
                    "but do not edit them or run delegated computation. Identify substantive defects and "
                    "give a clear accept/revise judgment for this assignment only.\n"
                )
                policy = (
                    "Independent review worker: do not accept on the Author's authority; inspect the argument itself. "
                    "Read only the named draft and artifacts; report missing inputs instead of searching elsewhere."
                )
            turns = PlatformTurns(
                self.client, self.scope, worker_directory, wait_seconds=0,
                registry=self.registry, poll_seconds=self.poll_seconds, capacity=self.capacity,
            )
            try:
                result = await turns.turn("worker", role, prompt, model, effort, policy=policy)
            except ProjectDraining:
                self._record_session(self.queue.get(job_id))
                self.queue.wait_for_reset(job_id)
            except PlatformPending:
                self._record_session(self.queue.get(job_id))
            except PlatformHTTPError as error:
                self._record_session(self.queue.get(job_id))
                if error.status == 429:
                    current = self.queue.get(job_id)
                    backoff = min(60.0, 2.0 ** current["retry_count"])
                    delay = max(random.uniform(0, backoff), error.retry_after_s or 0)
                    self.queue.defer_429(job_id, str(error), time.time() + delay)
                else:
                    self.queue.fail(job_id, str(error))
            except Exception as error:
                self._record_session(self.queue.get(job_id))
                self.queue.fail(job_id, f"{type(error).__name__}: {error}")
            else:
                self._record_session(self.queue.get(job_id))
                last_usage = result["usage"][-1] if result["usage"] else {}
                if (last_usage.get("served_by"), last_usage.get("reasoning_effort")) != (model, effort):
                    self.queue.fail(job_id, "PlatformError: worker did not report the requested model and effort")
                    self.report.delegation_job(self.queue.get(job_id))
                    continue
                if result["ultramath_signals"]:
                    self.queue.fail(job_id, "PlatformError: Ultramath activity was observed")
                    self.report.delegation_job(self.queue.get(job_id))
                    continue
                artifact_paths = sorted(
                    str(path) for path in artifacts.rglob("*") if path.is_file()
                ) if artifacts.exists() else []
                self.queue.complete(job_id, result["text"], artifact_paths, result["usage"])
            self.report.delegation_job(self.queue.get(job_id))

    async def archive_completed_workers(self) -> None:
        """Release one-shot agents only after their result or terminal failure is durable."""
        for job in self.queue.cleanup_pending():
            job_id = job["job_id"]
            try:
                for session in job["worker_sessions"]:
                    await self.client.call(
                        "session_set_archived", **self.scope, session=session, archived=True,
                    )
            except Exception as error:
                # The mathematical outcome is already terminal; record cleanup separately.
                self.queue.cleanup_failed(job_id, f"{type(error).__name__}: {error}")
            else:
                self.queue.mark_archived(job_id)
            self.report.delegation_job(self.queue.get(job_id))


def author_plugin_instructions(url: str) -> str:
    """Instructions are data, not credentials: the MCP endpoint never receives the Platform key."""
    request = {
        "name": "proofcouncil-delegation",
        "url": url,
        "tools": ["proofcouncil_delegate", "proofcouncil_job_status"],
    }
    return (
        "Before drafting, call skills_load for proofcouncil-in-turn-delegation and follow its "
        "startup procedure. It connects an invocation-local MCP adapter to the coordinator's "
        "loopback-only queue endpoint; no Platform key is supplied. The exact mcp_connect request is:\n"
        f"{json.dumps(request, indent=2)}\n"
        "Then call plugin-proofcouncil-delegation_proofcouncil_delegate(role, task, draft_ref) "
        "for focused compute or independent review work. It returns a job ID immediately. Poll "
        "plugin-proofcouncil-delegation_proofcouncil_job_status(job_id) while continuing your own "
        "work, and retrieve completed results before finalizing. Repeating identical delegate "
        "arguments reuses the same job; do not create a replacement job merely to poll it."
    )
