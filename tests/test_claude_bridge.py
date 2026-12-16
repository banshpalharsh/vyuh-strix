"""strix-claude bridge: Strix tools served to Claude Code over MCP (no LLM, no Docker).

The sandbox is the Agents SDK's unix_local backend; everything else is the real
bridge, server, hook script and Strix tool implementations.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from strix.claude_bridge import prompts
from strix.claude_bridge.scan import BridgeScan
from strix.claude_bridge.server import BridgeServer
from strix.core.paths import run_dir_for
from strix.report.state import ReportState, set_global_report_state
from strix.runtime.backends import register_backend


if TYPE_CHECKING:
    from pathlib import Path


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="unix_local sandbox")


async def _local_backend(**_: Any) -> tuple[Any, Any]:
    manifest = _["manifest"]
    client = UnixLocalSandboxClient()
    session = await client.create(manifest=manifest)
    await session.start()
    return client, session


def _text(result: Any) -> str:
    return "\n".join(getattr(c, "text", "") for c in result.content)


@pytest.fixture
def bridge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STRIX_RUNTIME_BACKEND", "bridgetest")
    monkeypatch.setenv("STRIX_TELEMETRY", "0")
    register_backend("bridgetest", _local_backend, supports_bind_mounts=False)
    return "bridge-test"


async def test_bridge_serves_strix_to_claude_code(bridge_env: str) -> None:  # noqa: PLR0915
    run_name = bridge_env
    scan_config = {
        "scan_id": run_name,
        "targets": [
            {
                "type": "web_application",
                "details": {"target_url": "http://app.test"},
                "original": "http://app.test",
            }
        ],
        "user_instructions": "",
        "run_name": run_name,
        "diff_scope": {"active": False},
        "scan_mode": "quick",
        "skills": [],
    }
    state = ReportState(run_name)
    state.set_scan_config(scan_config)
    state.save_run_data()
    set_global_report_state(state)

    scan = BridgeScan(
        scan_config=scan_config,
        run_name=run_name,
        image="unused",
        interactive=False,
        proxy=False,
    )
    server = BridgeServer(scan)
    await server.start()
    await scan.start()
    try:
        assert "YOU ARE THE ROOT AGENT" in scan.root_system_prompt
        assert "# Sandbox capability instructions" in scan.root_system_prompt
        assert "<claude_code_harness>" in scan.subagent_system_prompt
        assert "<cache_point>" not in scan.root_system_prompt

        async with httpx.AsyncClient() as client:
            assert (await client.post(server.mcp_url, json={})).status_code == 401

        headers = {"Authorization": f"Bearer {server.token}"}
        async with (
            streamablehttp_client(server.mcp_url, headers=headers) as (read, write, _),
            ClientSession(read, write) as mcp,
        ):
            await mcp.initialize()
            names = {t.name for t in (await mcp.list_tools()).tools}
            assert {"exec_command", "apply_patch", "create_agent", "finish_scan"} <= names
            assert "wait_for_user" not in names  # headless run

            out = await mcp.call_tool("exec_command", {"cmd": "echo bridge-$((6*7))"})
            assert "bridge-42" in _text(out)

            spawn = json.loads(
                _text(await mcp.call_tool("create_agent", {"name": "Recon", "task": "Map it."}))
            )
            child = spawn["agent_id"]
            assert spawn["launch"]["prompt"] == f"{prompts.AGENT_MARKER}{child}"
            brief = _text(await mcp.call_tool("get_agent_brief", {"agent_id": child}))
            assert f"You are agent Recon ({child})" in brief

            await mcp.call_tool(
                "send_message_to_agent", {"target_agent_id": child, "message": "check /admin"}
            )
            got = _text(await mcp.call_tool("think", {"thought": "ok", "agent_id": child}))
            assert "Inbox" in got
            assert "check /admin" in got

            async with httpx.AsyncClient(headers=headers) as client:
                stop = (await client.post(f"{server.base_url}/hook/stop", json={})).json()
            assert stop["decision"] == "block"

            transcript = run_dir_for(run_name) / "agent.jsonl"
            transcript.write_text(
                json.dumps({"type": "user", "message": {"content": f"STRIX_AGENT_ID={child}"}})
            )
            env = dict(
                os.environ, STRIX_BRIDGE_URL=server.base_url, STRIX_BRIDGE_TOKEN=server.token
            )
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "strix.claude_bridge.hook",
                "subagent-stop",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                env=env,
            )
            hook_out, _ = await proc.communicate(
                json.dumps({"agent_transcript_path": str(transcript)}).encode()
            )
            assert json.loads(hook_out)["decision"] == "block"

            waiting = asyncio.create_task(mcp.call_tool("wait_for_agents", {"timeout_seconds": 30}))
            await asyncio.sleep(0.5)
            await mcp.call_tool("agent_finish", {"result_summary": "mapped", "agent_id": child})
            assert "Completion report from Recon" in _text(await waiting)

            done = await mcp.call_tool(
                "finish_scan",
                {
                    "executive_summary": "x",
                    "methodology": "x",
                    "technical_analysis": "x",
                    "recommendations": "x",
                },
            )
            assert '"scan_completed": true' in _text(done)
            assert scan.finished
            assert await scan.on_root_stop() is None
    finally:
        await server.stop()
        await scan.close()
