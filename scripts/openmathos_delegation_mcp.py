#!/usr/bin/env python3
"""Standalone MCP tools for a project-local delegation queue."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from proofstack.openmathos_delegate import build_server  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--http", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = build_server(args.queue, host=args.host, port=args.port, http=args.http)
    server.run(transport="streamable-http" if args.http else "stdio")


if __name__ == "__main__":
    main()
