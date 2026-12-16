"""Read Claude Code session transcripts back as Strix-style history.

Strix's ``create_agent(inherit_context=True)`` hands the child its parent's
conversation as background. Under Claude Code the conversation lives in Claude
Code's own transcript files (``<config>/projects/<project>/<session>.jsonl``, and
sub-agent transcripts beside it), so the bridge reads it from there. Best effort:
when a transcript can't be found the child simply starts without it.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from strix.claude_bridge.prompts import AGENT_MARKER


logger = logging.getLogger(__name__)

# Upper bound on the inherited history handed to a child, keeping the most recent part.
MAX_HISTORY_CHARS = 120_000
_TOOL_RESULT_MAX_CHARS = 4_000


def claude_config_dir() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(raw).expanduser() if raw else Path.home() / ".claude"


def _first_lines(path: Path, limit: int = 40) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            return "".join(next(handle, "") for _ in range(limit))
    except OSError:
        return ""


def find_session_transcript(session_id: str) -> Path | None:
    projects = claude_config_dir() / "projects"
    if not session_id or not projects.is_dir():
        return None
    matches = sorted(
        projects.glob(f"*/{session_id}.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def find_agent_transcript(session_id: str, strix_agent_id: str) -> Path | None:
    """The Claude Code sub-agent transcript whose first prompt names ``strix_agent_id``."""
    projects = claude_config_dir() / "projects"
    if not session_id or not projects.is_dir():
        return None
    marker = f"{AGENT_MARKER}{strix_agent_id}"
    candidates = [
        *projects.glob(f"*/{session_id}/subagents/*.jsonl"),
        *projects.glob(f"*/{session_id}/**/agent-*.jsonl"),
    ]
    seen: set[Path] = set()
    for path in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        if path in seen:
            continue
        seen.add(path)
        if marker in _first_lines(path):
            return path
    return None


def _block_text(block: Any) -> str:  # noqa: PLR0911 - one return per block type.
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    kind = block.get("type")
    if kind == "text":
        return str(block.get("text") or "")
    if kind == "tool_use":
        args = json.dumps(block.get("input") or {}, ensure_ascii=False, default=str)
        return f"[tool call {block.get('name')}] {args}"
    if kind == "tool_result":
        content = block.get("content")
        if isinstance(content, list):
            text = "\n".join(_block_text(part) for part in content)
        else:
            text = str(content or "")
        if len(text) > _TOOL_RESULT_MAX_CHARS:
            text = text[:_TOOL_RESULT_MAX_CHARS] + "\n...[truncated]"
        return f"[tool result] {text}"
    if kind == "image":
        return "[image omitted]"
    return ""


def history_items(path: Path, *, max_chars: int = MAX_HISTORY_CHARS) -> list[dict[str, str]]:
    """User/assistant turns from a transcript, newest kept when over ``max_chars``."""
    items: list[dict[str, str]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        logger.warning("could not read Claude Code transcript %s", path, exc_info=True)
        return []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("type") not in ("user", "assistant"):
            continue
        if record.get("isMeta"):
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        text = "\n".join(t for t in (_block_text(b) for b in blocks) if t).strip()
        if text:
            items.append({"role": str(message.get("role") or record["type"]), "content": text})

    total = 0
    kept: list[dict[str, str]] = []
    for item in reversed(items):
        total += len(item["content"])
        if total > max_chars and kept:
            kept.append({"role": "system", "content": "[earlier history omitted]"})
            break
        kept.append(item)
    kept.reverse()
    return kept
