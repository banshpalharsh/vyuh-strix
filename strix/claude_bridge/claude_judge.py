"""Strix's internal one-shot LLM calls, answered by Claude Code in print mode.

Strix asks a model a few side questions outside the agent loop — today only the
vulnerability-report deduplication judge (:mod:`strix.report.dedupe`). Under the
bridge there is no API key, so the same request (same system prompt, same input)
goes to a fresh, tool-less ``claude -p`` process signed in with the user's plan.
It is an independent judge, exactly like Strix's separate dedupe call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any

from agents.items import ModelResponse
from agents.usage import Usage
from openai.types.responses import ResponseOutputMessage, ResponseOutputText

from strix.report import dedupe


if TYPE_CHECKING:
    from pathlib import Path


logger = logging.getLogger(__name__)

MODEL_PREFIX = "claude-code/"
_TIMEOUT_S = 300


class ClaudeCodePrintModel:
    """Implements the slice of the Agents SDK ``Model`` interface Strix's judges use."""

    def __init__(self, *, claude_bin: str, model: str | None, cwd: Path) -> None:
        self.claude_bin = claude_bin
        self.model = model
        self.cwd = cwd

    def _command(self, system_instructions: str | None) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--permission-prompts",
            "none",
        ]
        if system_instructions:
            cmd += ["--system-prompt", system_instructions]
        if self.model:
            cmd += ["--model", self.model]
        return cmd

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[Any],  # noqa: A002 - SDK parameter name.
        model_settings: Any = None,
        tools: Any = None,
        output_schema: Any = None,
        handoffs: Any = None,
        tracing: Any = None,
        *,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any = None,
    ) -> ModelResponse:
        del model_settings, tools, output_schema, handoffs, tracing
        del previous_response_id, conversation_id, prompt
        text_in = input if isinstance(input, str) else json.dumps(input, default=str)
        self.cwd.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        # Never let a judge call recurse into the bridge's own hooks or MCP server.
        for key in ("STRIX_BRIDGE_URL", "STRIX_BRIDGE_TOKEN"):
            env.pop(key, None)
        proc = await asyncio.create_subprocess_exec(
            *self._command(system_instructions),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(text_in.encode("utf-8")), _TIMEOUT_S
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise RuntimeError("claude -p judge call timed out") from None
        if proc.returncode != 0:
            detail = (stderr or stdout).decode("utf-8", "replace").strip()[:500]
            raise RuntimeError(f"claude -p exited {proc.returncode}: {detail}")
        try:
            payload = json.loads(stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise RuntimeError("claude -p returned non-JSON output") from exc
        if payload.get("is_error"):
            raise RuntimeError(f"claude -p reported an error: {str(payload.get('result'))[:500]}")
        text = str(payload.get("result") or "")
        usage_raw = payload.get("usage") or {}
        usage = Usage(
            requests=1,
            input_tokens=int(usage_raw.get("input_tokens") or 0),
            output_tokens=int(usage_raw.get("output_tokens") or 0),
            total_tokens=int(usage_raw.get("input_tokens") or 0)
            + int(usage_raw.get("output_tokens") or 0),
        )
        message = ResponseOutputMessage(
            id=f"msg_{uuid.uuid4().hex}",
            type="message",
            role="assistant",
            status="completed",
            content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
        )
        return ModelResponse(output=[message], usage=usage, response_id=None)


def install_dedupe_judge(*, claude_bin: str, model: str | None, cwd: Path) -> None:
    """Route :mod:`strix.report.dedupe` through ``claude -p``.

    Dedupe picks ``STRIX_DEDUPE_MODEL`` or falls back to ``STRIX_LLM``; the
    launcher sets ``STRIX_DEDUPE_MODEL=claude-code/<model>`` so the check runs,
    and this swaps in the model object it resolves.
    """
    judge = ClaudeCodePrintModel(claude_bin=claude_bin, model=model, cwd=cwd)

    def _resolve(_dedupe_settings: Any, _model_name: str) -> Any:
        return judge

    dedupe.resolve_dedupe_model = _resolve  # type: ignore[assignment]
