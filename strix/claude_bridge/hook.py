"""Claude Code ``Stop`` / ``SubagentStop`` hook for strix-claude runs.

Strix keeps an agent working until it calls its lifecycle tool
(``finish_scan`` for the root, ``agent_finish`` for a sub-agent), sending it back
when a turn ends early. Claude Code would simply stop, so this hook asks the
bridge whether the agent may stop and, if not, blocks with Strix's nudge.

Usage (wired by the launcher): ``python -m strix.claude_bridge.hook stop`` or
``... subagent-stop``. It reads the hook JSON on stdin and the bridge address
from ``STRIX_BRIDGE_URL`` / ``STRIX_BRIDGE_TOKEN``. Any failure lets the agent
stop, so a broken bridge never traps Claude Code in a loop.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any


_MARKER_RE = re.compile(r"STRIX_AGENT_ID=([0-9a-f]{8})")


def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    base = os.environ.get("STRIX_BRIDGE_URL", "").rstrip("/")
    token = os.environ.get("STRIX_BRIDGE_TOKEN", "")
    if not base or not token:
        return {}
    request = urllib.request.Request(  # noqa: S310 - fixed http://127.0.0.1 bridge URL.
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310  # nosec B310
        data = json.loads(response.read().decode("utf-8") or "{}")
    return data if isinstance(data, dict) else {}


def _strix_agent_id(hook_input: dict[str, Any]) -> str | None:
    path = hook_input.get("agent_transcript_path")
    if not path:
        return None
    try:
        with Path(str(path)).expanduser().open(encoding="utf-8", errors="replace") as handle:
            for _, line in zip(range(60), handle, strict=False):
                match = _MARKER_RE.search(line)
                if match:
                    return match.group(1)
    except OSError:
        return None
    return None


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    kind = args[0] if args else "stop"
    try:
        hook_input = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        hook_input = {}
    if not isinstance(hook_input, dict):
        hook_input = {}
    try:
        if kind == "subagent-stop":
            agent_id = _strix_agent_id(hook_input)
            if not agent_id:
                return 0
            decision = _post("/hook/subagent-stop", {"strix_agent_id": agent_id})
        else:
            decision = _post("/hook/stop", {})
    except Exception:  # noqa: BLE001 - a failing hook must never trap the agent.
        return 0
    if decision.get("decision") == "block" and decision.get("reason"):
        sys.stdout.write(json.dumps({"decision": "block", "reason": decision["reason"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
