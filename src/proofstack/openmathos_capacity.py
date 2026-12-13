"""Drain an exclusively managed Open Math OS worker project before recycling its chats."""

import asyncio
from contextlib import ExitStack, asynccontextmanager
import hashlib
import json
import logging
from pathlib import Path

from proofstack.openmathos import (
    PlatformError, PlatformHTTPError, PlatformPending, ProjectDraining, lock_run, save_json,
)

log = logging.getLogger(__name__)


class ProjectCapacity:
    LIMIT = 32

    def __init__(self, client, scope: dict, registry: Path):
        self.client = client
        self.scope = scope
        key = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        self.directory = registry.parent / (registry.name + ".projects") / key
        self.path = self.directory / "capacity.json"

    @asynccontextmanager
    async def _locked(self):
        # Never block the event loop behind another coordinator's archive request.
        with ExitStack() as stack:
            while True:
                try:
                    stack.enter_context(lock_run(self.directory))
                except PlatformPending:
                    await asyncio.sleep(0.1)
                else:
                    break
            data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {
                "scope": self.scope, "phase": "open", "cycles": 0,
                "sessions": [], "active": {}, "known": [],
            }
            if data["scope"] != self.scope:
                raise PlatformPending("Project capacity registry scope mismatch.")
            yield data

    async def admit(self, marker: str, receipt: Path, session: str | None, *, submitted=False):
        async with self._locked() as data:
            active = data["active"]
            if marker in active:
                return
            if not submitted:
                await self._maintain(data)
            # Reserve even while chat_create is still in flight in another process.
            occupied = set(data["sessions"]) | {
                item["session"] or key for key, item in active.items()
            }
            if not submitted and (data["phase"] != "open" or len(occupied) >= self.LIMIT):
                raise ProjectDraining("Waiting for active hosted turns to finish before project reset.")
            active[marker] = {"session": session, "receipt": str(receipt.resolve())}
            save_json(self.path, data)

    async def release(self, marker: str, session: str | None, *, completed=False, limit=False) -> bool:
        async with self._locked() as data:
            if data["active"].pop(marker, None) is None:
                return False
            if session and session not in data["known"]:
                data["known"].append(session)
            if completed and session not in data["sessions"]:
                data["sessions"].append(session)
            # A VM-wide refusal can persist if a different project is using the capacity.
            if completed and data["phase"] == "open":
                data.pop("limit_reset", None)
            if limit and data.get("limit_reset") and data["phase"] == "open":
                limit = False
            if limit:
                data["limit_reset"] = True
            if limit or len(data["sessions"]) >= self.LIMIT:
                data["phase"] = "draining"
            save_json(self.path, data)
            return limit

    async def maintain(self):
        async with self._locked() as data:
            await self._maintain(data)

    async def _rows(self, operation, field, **params):
        after = None
        while True:
            page = await self.client.call(operation, **params, after=after, limit=200)
            for item in page[field]:
                yield item
            after = page.get("next")
            if not after:
                break

    async def _project_state(self):
        async for item in self._rows("org_projects", "projects", team=self.scope["team"]):
            if item["name"] == self.scope["project"]:
                return item["state"]
        raise PlatformPending("Worker project missing from org_projects. Reset paused.")

    async def _maintain(self, data):
        if data["phase"] == "open" or data["active"]:
            return
        for attempt in range(3):
            try:
                return await self._reset(data)
            except PlatformPending:
                raise
            except PlatformError as exc:
                if attempt == 2 or (isinstance(exc, PlatformHTTPError) and exc.status < 500):
                    raise PlatformPending(f"Reset paused during {data['phase']}. Resume to reconcile: {exc}") from exc
                await asyncio.sleep(2 ** attempt)

    async def _reset(self, data):
        # Re-read before every attempt. A previous request may have succeeded without an ack.
        state = await self._project_state()
        if data["phase"] == "draining" and state != "active":
            raise PlatformPending("Refusing to restore a project archived outside this reset.")
        if data["phase"] in {"draining", "archiving"} and state == "active":
            known = set(data["known"])
            async for row in self._rows("project_sessions", "sessions", **self.scope, include_hidden=True):
                if row.get("archived_at") is None and row["session"] not in known:
                    raise PlatformPending("Unmanaged open chat in worker project. Check it before resuming.")
            data["phase"] = "archiving"
            save_json(self.path, data)
            log.info("Archiving drained worker project after %d sessions", len(data["sessions"]))
            state = (await self.client.call("project_archive", **self.scope)).get("state")
            if state != "archived":
                raise PlatformPending("Project archive unconfirmed. Resume to reconcile.")
        if state == "archived" and data["phase"] in {"archiving", "restoring"}:
            data["phase"] = "restoring"
            save_json(self.path, data)
            state = (await self.client.call("project_unarchive", **self.scope)).get("state")
        if data["phase"] != "restoring" or state != "active":
            raise PlatformPending("Project reactivation unconfirmed. Resume to reconcile.")
        data.update(phase="open", sessions=[], cycles=data["cycles"] + 1)
        save_json(self.path, data)
        log.info("Worker project active after reset %d", data["cycles"])
