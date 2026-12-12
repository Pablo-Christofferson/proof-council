#!/usr/bin/env python3
"""Check Open Math OS Platform authentication without model calls or key output."""

import json
import os
from pathlib import Path
import stat
import sys
import urllib.error
import urllib.request

BASE_URL = "https://os.openmathmodel.org/v1"
KEY_PATH = Path.home() / ".config" / "openmathos" / "platform.key"


def load_key() -> str:
    if key := os.environ.get("OPENMATHOS_PLATFORM_KEY"):
        return key
    try:
        metadata = KEY_PATH.lstat()
    except FileNotFoundError:
        raise SystemExit(
            "No key found: set OPENMATHOS_PLATFORM_KEY or create "
            f"{KEY_PATH} with mode 0600."
        )
    if not stat.S_ISREG(metadata.st_mode):
        raise SystemExit(f"Refusing non-regular key file: {KEY_PATH}")
    if stat.S_IMODE(metadata.st_mode) != 0o600:
        raise SystemExit(f"Refusing key file whose mode is not 0600: {KEY_PATH}")
    if not (key := KEY_PATH.read_text(encoding="utf-8").strip()):
        raise SystemExit(f"Key file is empty: {KEY_PATH}")
    return key


def post(key: str, operation: str, body: dict) -> dict:
    request = urllib.request.Request(
        f"{BASE_URL}/{operation}",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "ProofCouncil/0.1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read(1_048_577)
            if len(payload) > 1_048_576:
                raise SystemExit(f"{operation}: response exceeded 1 MiB")
            return json.loads(payload)
    except urllib.error.HTTPError as error:
        raise SystemExit(f"{operation}: HTTP {error.code}; authentication/access check failed")
    except urllib.error.URLError as error:
        raise SystemExit(f"{operation}: network error: {error.reason}")
    except json.JSONDecodeError:
        raise SystemExit(f"{operation}: server returned invalid JSON")


def main() -> int:
    key = load_key()
    teams = post(key, "orgs", {"limit": 200}).get("orgs", [])
    print("Platform authentication succeeded; no model call was made.")
    for team in teams:
        print(f"TEAM id={team['id']} name={team['name']}")

    if team_id := os.environ.get("OPENMATHOS_TEAM"):
        projects = post(
            key, "org_projects", {"team": team_id, "limit": 200}
        ).get("projects", [])
        print(f"Projects visible for OPENMATHOS_TEAM={team_id}:")
        for project in projects:
            print(
                f"PROJECT name={project['name']} id={project.get('id')} "
                f"display_name={project['display_name']}"
            )
        if project_name := os.environ.get("OPENMATHOS_PROJECT"):
            if any(project["name"] == project_name for project in projects):
                print(f"OPENMATHOS_PROJECT={project_name} was found.")
            else:
                print(
                    f"OPENMATHOS_PROJECT={project_name} was not found among project names.",
                    file=sys.stderr,
                )
                return 1
    else:
        print("Set OPENMATHOS_TEAM to a listed team id to check its projects.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
