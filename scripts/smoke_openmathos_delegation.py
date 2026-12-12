#!/usr/bin/env python3
"""Small live Author/MCP/worker check; creates two standard chats and no proof run."""

import argparse
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from proofstack.openmathos import PlatformClient, PlatformTurns, ToolReport, load_platform_key  # noqa: E402
from proofstack.openmathos_delegate import (  # noqa: E402
    DelegationDispatcher, DelegationHTTPServer, DelegationQueue, author_plugin_instructions,
)


async def main(args):
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    queue = DelegationQueue(root / "platform" / "delegation.sqlite3")
    server = DelegationHTTPServer(queue)
    await server.start()
    try:
        client = PlatformClient(load_platform_key())
        scope = {"team": args.team, "project": args.project}
        report = ToolReport(root / "platform" / "tool-report.json")
        dispatcher = DelegationDispatcher(
            client, scope, root, queue, root / "compute.sqlite3", report,
            {"compute": ("moonshotai/kimi-k3.1-pro", "max"), "review": ("z-ai/glm-5.3", "max")},
        )
        prompt = (
            author_plugin_instructions(server.url)
            + "\n\nThis is a bounded tool smoke, not a proof run. Connect and delegate exactly one "
            "review job with task 'Independently confirm that 2 + 2 = 4; answer CONFIRMED.' and "
            "draft_ref 'smoke-arithmetic'. Continue by polling its job status until complete. "
            "Return the job ID, state and result. Do not create any other jobs."
        )
        turns = PlatformTurns(
            client, scope, root / "author", wait_seconds=900, registry=root / "compute.sqlite3",
        )
        result = await turns.turn(
            "author", "author", prompt, "moonshotai/kimi-k3.1-pro", "max",
            policy="Use only the Proof Council skill, mcp_connect and the two delegation tools.",
            wait_seconds=900, on_poll=dispatcher.poll,
        )
        # This smoke creates exactly one request; recover it from the durable report.
        entries = json.loads(report.path.read_text())["delegation_jobs"]
        assert len(entries) == 1, entries
        job_id, entry = next(iter(entries.items()))
        assert entry["status"] == "completed", entry
        assert entry["worker_sessions"], entry
        author_session = json.loads((turns.directory / "author.json").read_text(encoding="utf-8"))["session"]
        assert author_session not in entry["worker_sessions"]
        allowed = {
            "skills_load", "mcp_connect", "plugin-proofcouncil-delegation_proofcouncil_delegate",
            "plugin-proofcouncil-delegation_proofcouncil_job_status",
        }
        assert set(result["tools"]) <= allowed, result["tools"]
        assert "mcp_connect" in result["tools"], result["tools"]
        assert "plugin-proofcouncil-delegation_proofcouncil_delegate" in result["tools"], result["tools"]
        summary = {
            "job_id": job_id, "state": entry["status"], "result": entry["outcome"],
            "author_tools": result["tools"], "worker_sessions": entry["worker_sessions"],
            "tool_report": str(report.path),
        }
        (root / "smoke-result.json").write_text(json.dumps(summary, indent=2) + "\n")
        print(json.dumps(summary, indent=2))
    finally:
        await server.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--team", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
