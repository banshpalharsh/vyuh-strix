"""A Strix scan whose agents are Claude Code sessions instead of LLM API calls.

:class:`BridgeScan` mirrors :func:`strix.core.runner.run_strix_scan` up to the
point where Strix would start calling a model: same run directory and state
files, same sandbox and Caido proxy, same coordinator and agent graph, same user
MCP connections, same system prompts (byte for byte, including the sandbox
instructions the Agents SDK adds), and the same tool objects with every Strix
wrapper applied. Instead of running the model loop it executes tool calls that
Claude Code sends over MCP, on behalf of whichever Strix agent made them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from agents.sandbox.runtime_agent_preparation import build_sandbox_instructions
from agents.tool import FunctionTool, ToolOutputImage, ToolOutputText, invoke_function_tool
from agents.tool_context import ToolContext
from agents.usage import Usage

from strix.agents.factory import build_strix_agent
from strix.agents.prompt import CACHE_POINT
from strix.claude_bridge import prompts
from strix.claude_bridge.transcripts import (
    find_agent_transcript,
    find_session_transcript,
    history_items,
)
from strix.config import load_settings
from strix.core.action_approvals import ActionApprovalGuard, build_execution_facts
from strix.core.agent_processes import KEEP_PROCESSES_KEY, reap_agent_processes
from strix.core.agents import ACTIVE_STATUSES, AgentCoordinator
from strix.core.execution import notify_parent_on_terminal
from strix.core.hooks import SUBAGENT_TURN_LIMITS_KEY
from strix.core.inputs import (
    build_root_task,
    build_scan_targets,
    build_scope_context,
    child_initial_input,
)
from strix.core.paths import run_dir_for, runtime_state_dir
from strix.runtime import session_manager
from strix.skills import load_skills
from strix.tools.output_store import WORKSPACE_SPILL_DIR, configure_spill_writer


if TYPE_CHECKING:
    from collections.abc import Callable

    from strix.tools.mcp import McpRegistry


logger = logging.getLogger(__name__)

ROOT_NAME = "Root Agent"
TERMINAL = frozenset({"completed", "stopped", "crashed", "failed"})

# Strix tools the bridge answers itself, because they talk to the model loop
# (parking, the user) rather than to the scan.
_BRIDGE_TOOLS = ("get_agent_brief",)
# A registered sub-agent that Claude Code never starts is given up on after this.
_LAUNCH_GRACE_S = 240.0
# How often a long tool call sends an MCP progress notification so the client
# does not treat it as stalled.
PROGRESS_INTERVAL_S = 15.0
# Times an agent that ends its turn too early is sent back before it is let go.
MAX_ROOT_NUDGES = {"interactive": 3, "headless": 8}
MAX_SUBAGENT_NUDGES = 4

_GET_AGENT_BRIEF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        prompts.AGENT_ID_ARG: {
            "type": "string",
            "description": "Your Strix agent id, from your first message "
            f"({prompts.AGENT_MARKER}<agent_id>).",
        }
    },
    "required": [prompts.AGENT_ID_ARG],
    "additionalProperties": False,
}
_GET_AGENT_BRIEF_DESCRIPTION = (
    "Sub-agents only, first call: returns your Strix identity, task, inherited context and "
    "assigned specialist skills. Treat the result as the rest of your system instructions."
)


class _MailboxSession:
    """Stand-in for an Agents SDK session.

    Strix drains an agent's mailbox into its SDK session; under the bridge the
    messages are handed to the agent in its next tool result instead, so there
    is nothing to persist here.
    """

    async def add_items(self, items: list[Any]) -> None:
        del items

    async def get_items(self, limit: int | None = None) -> list[Any]:
        del limit
        return []


# Typed loosely on purpose: it stands in for an Agents SDK ``Session``.
_MAILBOX_SESSION: Any = _MailboxSession()


@dataclass
class ToolCallResult:
    content: list[dict[str, Any]]
    is_error: bool = False


@dataclass
class _AgentState:
    context: dict[str, Any]
    brief: str = ""
    started: bool = False
    registered_at: float = field(default_factory=time.monotonic)
    nudges: int = 0


class BridgeScan:
    """Owns one Strix scan run driven by Claude Code."""

    def __init__(
        self,
        *,
        scan_config: dict[str, Any],
        run_name: str,
        image: str,
        local_sources: list[dict[str, Any]] | None = None,
        extra_files: Any = None,
        interactive: bool = True,
        proxy: bool = True,
        session_id: str | None = None,
        status_sink: Callable[[str], None] | None = None,
    ) -> None:
        self.scan_config = scan_config
        self.run_name = run_name
        self.image = image
        self.local_sources = list(local_sources or [])
        self.extra_files = extra_files
        self.interactive = interactive
        self.proxy = proxy
        self.session_id = session_id
        self.status_sink = status_sink

        self.coordinator = AgentCoordinator()
        self.root_id = ""
        self.root_task = ""
        self.root_system_prompt = ""
        self.subagent_system_prompt = ""
        self.tools: dict[str, FunctionTool] = {}
        self.finished = False
        self.yield_requested = False
        self.strix_web_search = False

        self._agents: dict[str, _AgentState] = {}
        self._bundle: dict[str, Any] | None = None
        self._mcp_registry: McpRegistry | None = None
        self._watchdog: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._start_error: BaseException | None = None

    # ------------------------------------------------------------------ setup

    def _report(self, phase: str) -> None:
        logger.info("bridge: %s", phase)
        if self.status_sink is not None:
            with contextlib.suppress(Exception):
                self.status_sink(phase)

    async def start(self) -> None:
        try:
            await self._start()
        except BaseException as exc:
            self._start_error = exc
            raise
        finally:
            self._ready.set()

    async def wait_ready(self) -> None:
        await self._ready.wait()
        if self._start_error is not None:
            raise RuntimeError(f"Strix bridge failed to start: {self._start_error}")

    async def _start(self) -> None:  # noqa: PLR0912, PLR0915 - mirrors run_strix_scan.
        settings = load_settings()
        run_dir = run_dir_for(self.run_name)
        run_dir.mkdir(parents=True, exist_ok=True)
        state_dir = runtime_state_dir(run_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        agents_path = state_dir / "agents.json"
        is_resume = agents_path.exists()

        coordinator = self.coordinator
        coordinator.action_approvals = ActionApprovalGuard(
            settings.action_approvals, default_model=settings.llm.model or "claude-code"
        )
        coordinator.set_snapshot_path(agents_path)
        coordinator.set_budget_policy("stop")

        from strix.tools.coverage.tools import hydrate_coverage_from_disk
        from strix.tools.notes.tools import hydrate_notes_from_disk
        from strix.tools.test_objects.tools import (
            hydrate_test_objects_from_disk,
            seed_provisioned_accounts,
        )
        from strix.tools.threat_model.tools import hydrate_threat_models_from_disk
        from strix.tools.todo.tools import hydrate_todos_from_disk

        hydrate_todos_from_disk(state_dir)
        hydrate_notes_from_disk(state_dir)
        hydrate_test_objects_from_disk(state_dir)
        seed_provisioned_accounts(str(self.scan_config.get("user_instructions") or ""))
        hydrate_coverage_from_disk(state_dir)
        hydrate_threat_models_from_disk(state_dir)

        if is_resume:
            snap = json.loads(agents_path.read_text(encoding="utf-8"))
            await coordinator.restore(snap)
            await coordinator.clear_restored_provider_pause()
            root = next((a for a, p in coordinator.parent_of.items() if p is None), None)
            if root is None:
                raise RuntimeError("agents.json has no root agent")
            self.root_id = root
            # The Claude Code sub-agents of the earlier session are gone; let
            # their parents know instead of leaving them waiting.
            for aid, status in list(coordinator.statuses.items()):
                if aid != root and status in ACTIVE_STATUSES:
                    await coordinator.set_status(
                        aid, "stopped", error="Run was interrupted; this sub-agent did not resume."
                    )
                    await notify_parent_on_terminal(coordinator, aid, "stopped")
            await coordinator.mark_running(root)
        else:
            self.root_id = uuid.uuid4().hex[:8]

        self._report("Starting the Strix sandbox")
        bundle = await session_manager.create_or_reuse(
            self.run_name,
            image=self.image,
            local_sources=self.local_sources,
            extra_files=self.extra_files,
            status_sink=self.status_sink,
            proxy=self.proxy,
        )
        self._bundle = bundle
        sandbox_session = bundle["session"]

        async def _spill_to_workspace(output_id: str, text: str) -> str | None:
            path = f"{WORKSPACE_SPILL_DIR}/{output_id}.txt"
            try:
                await sandbox_session.write(Path(path), io.BytesIO(text.encode("utf-8")))
            except Exception:
                logger.exception("failed to spill tool output to sandbox workspace")
                return None
            return path

        configure_spill_writer(_spill_to_workspace)

        targets = self.scan_config.get("targets") or []
        scan_mode = str(self.scan_config.get("scan_mode") or "deep")
        is_whitebox = any(t.get("type") == "local_code" for t in targets)
        diff_scope = self.scan_config.get("diff_scope")
        is_diff_scoped = bool(isinstance(diff_scope, dict) and diff_scope.get("active"))
        skills = list(self.scan_config.get("skills") or [])
        self.root_task = build_root_task(self.scan_config)
        scope_context = build_scope_context(self.scan_config)
        await self._connect_user_mcps(scope_context)

        from strix.interface.environment import _missing_web_search_vars

        self.strix_web_search = not _missing_web_search_vars(settings.integrations)

        common: dict[str, Any] = {
            "scan_mode": scan_mode,
            "is_whitebox": is_whitebox,
            "is_diff_scoped": is_diff_scoped,
            "interactive": self.interactive,
            "parallel_tool_calls": True,
            # Claude Code sends JSON tool calls, so apply_patch rides as a function
            # tool the way it does on Chat Completions routes.
            "chat_completions_tools": True,
            "strict_tool_schemas": True,
            "system_prompt_context": scope_context,
            "supports_images": True,
            "proxy_tools": self.proxy,
        }
        root_agent = build_strix_agent(name=ROOT_NAME, skills=skills, is_root=True, **common)
        child_agent = build_strix_agent(name="Sub-agent", skills=[], is_root=False, **common)

        capabilities = []
        for capability in root_agent.capabilities:
            bound = capability.clone()
            bound.bind(sandbox_session)
            capabilities.append(bound)
        capability_tools = [tool for cap in capabilities for tool in cap.tools()]

        tools: dict[str, FunctionTool] = {}
        for tool in [*root_agent.tools, *child_agent.tools, *capability_tools]:
            if not isinstance(tool, FunctionTool):
                logger.warning("bridge: skipping non-function tool %r", tool)
                continue
            if tool.name in ("web_search", "web_get_contents") and not self.strix_web_search:
                continue
            tools.setdefault(tool.name, tool)
        self.tools = tools

        manifest = sandbox_session.state.manifest
        self.root_system_prompt = (
            await self._sandbox_instructions(root_agent, capabilities, manifest)
            + "\n\n"
            + prompts.root_harness_note(
                root_id=self.root_id,
                interactive=self.interactive,
                strix_web_search=self.strix_web_search,
            )
        )
        self.subagent_system_prompt = (
            await self._sandbox_instructions(child_agent, capabilities, manifest)
            + "\n\n"
            + prompts.subagent_harness_note(strix_web_search=self.strix_web_search)
        )

        self._base_context: dict[str, Any] = {
            "coordinator": coordinator,
            "sandbox_session": sandbox_session,
            "caido_client": bundle["caido_client"],
            "mcp_registry": self._mcp_registry,
            "started_at": time.monotonic(),
            # Tools see a non-interactive run: waits block in the tool call itself,
            # because there is no Strix loop to wake a parked agent.
            "interactive": False,
            "spawn_child_agent": self._spawn_child_agent,
            "scan_targets": build_scan_targets(self.scan_config),
            "approval_execution_facts": build_execution_facts(scope_context, self.local_sources),
            "max_context_images": settings.runtime.max_context_images,
            "supports_images": True,
            "coverage_tools": True,
            SUBAGENT_TURN_LIMITS_KEY: {},
        }

        if not is_resume:
            await coordinator.register(
                self.root_id, ROOT_NAME, parent_id=None, task=self.root_task, skills=skills
            )
        await coordinator.attach_runtime(self.root_id, session=_MAILBOX_SESSION, model="claude")
        self._agents[self.root_id] = _AgentState(
            context=self._agent_context(self.root_id, parent_id=None, task=self.root_task),
            started=True,
        )
        if is_resume:
            for aid, parent in coordinator.parent_of.items():
                if aid != self.root_id:
                    self._agents[aid] = _AgentState(
                        context=self._agent_context(
                            aid,
                            parent_id=parent,
                            task=coordinator.metadata.get(aid, {}).get("task", ""),
                        ),
                        started=True,
                    )
                    await coordinator.attach_runtime(aid, session=_MAILBOX_SESSION, resumable=False)
        self._watchdog = asyncio.create_task(self._launch_watchdog())
        self._report("Sandbox ready")

    async def _sandbox_instructions(
        self, agent: Any, capabilities: list[Any], manifest: Any
    ) -> str:
        """The exact system prompt the Agents SDK would send for ``agent``."""
        build = build_sandbox_instructions(
            base_instructions=agent.base_instructions,
            additional_instructions=agent.instructions,
            capabilities=capabilities,
            manifest=manifest,
        )

        text = await build(SimpleNamespace(context={}), agent)  # type: ignore[arg-type]
        return (text or "").replace(CACHE_POINT, "").strip()

    async def _connect_user_mcps(self, scope_context: dict[str, Any]) -> None:
        """The user's own MCP servers (~/.strix/mcp-servers.json), as Strix connects them."""
        from strix.core.runner import (
            _MCP_PROMPT_WARMUP_TIMEOUT_SECONDS,
            _mcp_prompt_roster,
            _mcp_roster_payload,
            _persist_mcp_status,
            _record_mcp_connections,
        )
        from strix.tools.mcp import McpConnectionRequest, McpRegistry, load_user_mcp_configs

        registry = McpRegistry()
        self._mcp_registry = registry
        try:
            requests = [McpConnectionRequest(config=c) for c in load_user_mcp_configs()]
            if not requests:
                return
            for request in requests:
                registry.register(request)
            _record_mcp_connections(registry.names())
            scope_context["mcp_available"] = True
            scope_context["mcp_connections"] = _mcp_prompt_roster(registry)

            def _emit() -> None:
                scope_context["mcp_connections"] = _mcp_prompt_roster(registry)
                _persist_mcp_status(_mcp_roster_payload(registry))

            registry.set_status_sink(_emit)
            _emit()
            warmup = registry.start_warmup(max_concurrency=6)
            await asyncio.wait({warmup}, timeout=_MCP_PROMPT_WARMUP_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("Failed to configure user MCP servers; continuing without them")

    def _agent_context(self, agent_id: str, *, parent_id: str | None, task: str) -> dict[str, Any]:
        context = dict(self._base_context)
        context["agent_id"] = agent_id
        context["parent_id"] = parent_id
        if parent_id is not None:
            context["task"] = task
        return context

    # ------------------------------------------------------------ sub-agents

    async def _spawn_child_agent(
        self,
        *,
        parent_ctx: dict[str, Any],
        name: str,
        task: str,
        skills: list[str],
        parent_history: list[Any],
        **_: Any,
    ) -> dict[str, Any]:
        """``create_agent``'s spawner: register the child and brief it for Claude Code."""
        parent_id = str(parent_ctx["agent_id"])
        child_id = uuid.uuid4().hex[:8]
        await self.coordinator.register(child_id, name, parent_id, task=task, skills=skills)
        await self.coordinator.attach_runtime(
            child_id, session=_MAILBOX_SESSION, model="claude", resumable=False
        )

        history = list(parent_history or [])
        if not history and parent_ctx.get("_bridge_inherit_context", True):
            history = self._transcript_history(parent_id)

        message = child_initial_input(
            name=name,
            child_id=child_id,
            parent_id=parent_id,
            task=task,
            parent_history=history,
            finish_tool="agent_finish",
        )[0]["content"]
        skill_content = load_skills(list(skills), supports_images=True, coverage_tools=True)
        brief_parts = [message]
        if skill_content:
            blocks = "\n".join(f"<{n}>\n{body}\n</{n}>" for n, body in skill_content.items())
            brief_parts.append(f"<specialized_knowledge>\n{blocks}\n</specialized_knowledge>")
        brief_parts.append(
            f'Pass agent_id="{child_id}" on every {prompts.TOOL_PREFIX} call. '
            f"Finish with {prompts.TOOL_PREFIX}agent_finish."
        )
        self._agents[child_id] = _AgentState(
            context=self._agent_context(child_id, parent_id=parent_id, task=task),
            brief="\n\n".join(brief_parts),
        )
        logger.info("bridge: registered sub-agent %s (%s) parent=%s", child_id, name, parent_id)
        return {
            "success": True,
            "agent_id": child_id,
            "name": name,
            "parent_id": parent_id,
            "message": (
                f"Registered '{name}' ({child_id}). It is NOT running yet: start it now with "
                "the Agent tool (Task in some Claude Code versions) using `launch`."
            ),
            "launch": {
                "tool": "Agent",
                "subagent_type": prompts.SUBAGENT_TYPE,
                "description": name[:60],
                "prompt": f"{prompts.AGENT_MARKER}{child_id}",
                "run_in_background": True,
            },
        }

    def _transcript_history(self, agent_id: str) -> list[dict[str, str]]:
        if not self.session_id:
            return []
        try:
            if agent_id == self.root_id:
                path = find_session_transcript(self.session_id)
            else:
                path = find_agent_transcript(self.session_id, agent_id)
            return history_items(path) if path is not None else []
        except Exception:  # noqa: BLE001 - inherited history is best effort.
            logger.warning("could not read parent history for %s", agent_id, exc_info=True)
            return []

    async def _launch_watchdog(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            for aid, state in list(self._agents.items()):
                if state.started or now - state.registered_at < _LAUNCH_GRACE_S:
                    continue
                state.started = True  # handled; never revisit
                async with self.coordinator._lock:
                    status = self.coordinator.statuses.get(aid)
                if status not in ACTIVE_STATUSES:
                    continue
                logger.warning("bridge: sub-agent %s was never started; marking failed", aid)
                await self.coordinator.set_status(
                    aid, "failed", error="Registered with create_agent but never started."
                )
                await notify_parent_on_terminal(self.coordinator, aid, "failed")

    async def agent_session_ended(self, agent_id: str) -> None:
        """A sub-agent's Claude Code session ended without ``agent_finish``."""
        async with self.coordinator._lock:
            status = self.coordinator.statuses.get(agent_id)
        if status is None or status in TERMINAL:
            return
        await self.coordinator.set_status(
            agent_id, "failed", error="Claude Code sub-agent ended without calling agent_finish."
        )
        await notify_parent_on_terminal(self.coordinator, agent_id, "failed")
        state = self._agents.get(agent_id)
        if state is not None and not state.context.get(KEEP_PROCESSES_KEY):
            await reap_agent_processes(state.context.get("sandbox_session"), agent_id)

    # ----------------------------------------------------------------- hooks

    async def on_root_stop(self) -> str | None:
        """Called when the root's turn ends. Returns a nudge, or None to let it stop."""
        if self.finished:
            return None
        if self.yield_requested:
            self.yield_requested = False
            return None
        state = self._agents.get(self.root_id)
        if state is None:
            return None
        limit = MAX_ROOT_NUDGES["interactive" if self.interactive else "headless"]
        if state.nudges >= limit:
            logger.warning("bridge: root stopped %d times without finishing; letting it", limit)
            state.nudges = 0
            return None
        state.nudges += 1
        active = await self.coordinator.active_agents_except(self.root_id)
        return prompts.stop_nudge_root(interactive=self.interactive, active_children=len(active))

    async def on_subagent_stop(self, agent_id: str) -> str | None:
        state = self._agents.get(agent_id)
        if state is None or agent_id == self.root_id:
            return None
        async with self.coordinator._lock:
            status = self.coordinator.statuses.get(agent_id)
        if status is None or status in TERMINAL:
            return None
        if state.nudges >= MAX_SUBAGENT_NUDGES:
            await self.agent_session_ended(agent_id)
            return None
        state.nudges += 1
        return prompts.stop_nudge_subagent(agent_id)

    async def status(self) -> dict[str, Any]:
        parents, statuses, names, errors = await self.coordinator.graph_snapshot()
        return {
            "run_name": self.run_name,
            "root_id": self.root_id,
            "finished": self.finished,
            "agents": [
                {
                    "agent_id": aid,
                    "name": names.get(aid, aid),
                    "parent_id": parents.get(aid),
                    "status": status,
                    "error": errors.get(aid),
                }
                for aid, status in statuses.items()
            ],
        }

    # ----------------------------------------------------------------- tools

    def list_tools(self) -> list[dict[str, Any]]:
        specs = []
        for name, tool in self.tools.items():
            schema = json.loads(json.dumps(tool.params_json_schema))
            schema.setdefault("type", "object")
            props = schema.setdefault("properties", {})
            props[prompts.AGENT_ID_ARG] = {
                "type": "string",
                "description": (
                    "Your Strix agent id. Sub-agents must always pass it; the root agent "
                    "may leave it out."
                ),
            }
            specs.append({"name": name, "description": tool.description, "inputSchema": schema})
        specs.append(
            {
                "name": "get_agent_brief",
                "description": _GET_AGENT_BRIEF_DESCRIPTION,
                "inputSchema": _GET_AGENT_BRIEF_SCHEMA,
            }
        )
        return specs

    async def call_tool(self, name: str, arguments: dict[str, Any] | None) -> ToolCallResult:
        args = dict(arguments or {})
        agent_id = str(args.pop(prompts.AGENT_ID_ARG, "") or self.root_id).strip()
        state = self._agents.get(agent_id)
        if state is None:
            known = ", ".join(sorted(self._agents)) or "none"
            return _error(
                f"Unknown agent_id '{agent_id}'. Known Strix agents: {known}. Sub-agents use the "
                f"id from their first message ({prompts.AGENT_MARKER}<id>)."
            )

        if name == "get_agent_brief":
            return await self._get_agent_brief(agent_id, state)

        tool = self.tools.get(name)
        if tool is None:
            return _error(f"Unknown Strix tool '{name}'.")

        blocked = await self._lifecycle_block(agent_id, name)
        if blocked is not None:
            return _error(blocked)

        state.started = True
        state.nudges = 0
        if agent_id == self.root_id:
            self.yield_requested = False
            if await self.coordinator.wait_kind_of(agent_id) == "user":
                # The operator answered: the root is working again.
                await self.coordinator.mark_running(agent_id)

        if name == "wait_for_user":
            return await self._wait_for_user(agent_id)

        context = state.context
        if name == "create_agent":
            context["_bridge_inherit_context"] = bool(args.get("inherit_context", True))

        raw = json.dumps(args, ensure_ascii=False)
        tool_ctx = ToolContext(
            context=context,
            usage=Usage(),
            tool_name=name,
            tool_call_id=f"call_{uuid.uuid4().hex[:12]}",
            tool_arguments=raw,
        )
        try:
            result = await invoke_function_tool(function_tool=tool, context=tool_ctx, arguments=raw)
        except Exception as exc:  # noqa: BLE001 - every failure goes back to the model.
            logger.debug("bridge: tool %s failed", name, exc_info=True)
            result = f"{name} failed: {exc}"

        await self._after_tool(agent_id, name, result, context)
        content = _to_content(result)
        if name != "wait_for_agents":
            inbox = await self._drain_inbox(agent_id)
            if inbox:
                content.append({"type": "text", "text": inbox})
        return ToolCallResult(content=content)

    async def _lifecycle_block(self, agent_id: str, name: str) -> str | None:
        async with self.coordinator._lock:
            status = self.coordinator.statuses.get(agent_id)
            error = self.coordinator.errors.get(agent_id)
        if agent_id == self.root_id:
            if self.finished and name not in ("view_agent_graph", "list_reports", "get_report"):
                return "The scan is finished (finish_scan succeeded). Stop now."
            return None
        if status == "stopped" and name != "agent_finish":
            return (
                f"Agent {agent_id} was stopped by another agent. Call "
                f"{prompts.TOOL_PREFIX}agent_finish now with what you have, then stop."
            )
        if status in ("completed", "failed", "crashed"):
            detail = f" ({error})" if error else ""
            return (
                f"Agent {agent_id} is already {status}{detail}. You cannot act any more: "
                "reply with a one-line summary and stop."
            )
        return None

    async def _get_agent_brief(self, agent_id: str, state: _AgentState) -> ToolCallResult:
        if agent_id == self.root_id:
            return _error("The root agent has no brief; its instructions are its system prompt.")
        first = not state.started
        state.started = True
        async with self.coordinator._lock:
            status = self.coordinator.statuses.get(agent_id)
        if status in TERMINAL:
            return _error(f"Agent {agent_id} is already {status}; there is nothing to do. Stop.")
        if not first:
            note = "(You already received this brief. Continue your task.)\n\n"
        else:
            note = ""
            await self.coordinator.mark_running(agent_id)
        text = note + state.brief
        inbox = await self._drain_inbox(agent_id)
        content = [{"type": "text", "text": text}]
        if inbox:
            content.append({"type": "text", "text": inbox})
        return ToolCallResult(content=content)

    async def _wait_for_user(self, agent_id: str) -> ToolCallResult:
        if agent_id != self.root_id or not self.interactive:
            return _error(
                "No operator is attached to this agent. Keep working, and finish with "
                "agent_finish (sub-agent) or finish_scan (root)."
            )
        inbox = await self._drain_inbox(agent_id)
        if inbox:
            return ToolCallResult(
                content=[
                    {
                        "type": "text",
                        "text": json.dumps({"success": True, "wait_outcome": "message_arrived"}),
                    },
                    {"type": "text", "text": inbox},
                ]
            )
        await self.coordinator.park_waiting(agent_id, wait_kind="user")
        self.yield_requested = True
        return ToolCallResult(
            content=[
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "success": True,
                            "wait_outcome": "waiting",
                            "note": "Control is with the operator. End your turn now, with no "
                            "further text or tool calls.",
                        }
                    ),
                }
            ]
        )

    async def _after_tool(
        self, agent_id: str, name: str, result: Any, context: dict[str, Any]
    ) -> None:
        parsed: dict[str, Any] = {}
        if isinstance(result, str):
            with contextlib.suppress(ValueError, TypeError):
                loaded = json.loads(result)
                parsed = loaded if isinstance(loaded, dict) else {}
        if name == "finish_scan" and parsed.get("success") and parsed.get("scan_completed"):
            self.finished = True
            self._report("finish_scan succeeded")
        elif name == "agent_finish" and parsed.get("success") and parsed.get("agent_completed"):
            if not context.get(KEEP_PROCESSES_KEY):
                await reap_agent_processes(context.get("sandbox_session"), agent_id)
        elif name == "stop_agent" and parsed.get("success"):
            target = str(parsed.get("target_agent_id") or "")
            cascade = bool(parsed.get("cascade", True))
            for aid in self._subtree(target) if cascade else [target]:
                state = self._agents.get(aid)
                if state is not None and not state.context.get(KEEP_PROCESSES_KEY):
                    await reap_agent_processes(state.context.get("sandbox_session"), aid)

    def _subtree(self, agent_id: str) -> list[str]:
        order = [agent_id]
        for aid in order:
            order.extend(a for a, p in self.coordinator.parent_of.items() if p == aid)
        return order

    async def _drain_inbox(self, agent_id: str) -> str:
        pending, items = await self.coordinator.consume_pending(agent_id, include_items=True)
        if pending <= 0 or not items:
            return ""
        await self.coordinator.mark_running(agent_id)
        body = "\n\n".join(str(i.get("content", "")) for i in items if isinstance(i, dict))
        return f"== Inbox: {len(items)} new message(s) ==\n{body}"

    # -------------------------------------------------------------- teardown

    async def close(self) -> None:
        if self._watchdog is not None:
            self._watchdog.cancel()
            with contextlib.suppress(BaseException):
                await self._watchdog
        self.coordinator.mark_shutting_down()
        if self.coordinator.action_approvals is not None:
            self.coordinator.action_approvals.block_pending()
        configure_spill_writer(None)
        if self._mcp_registry is not None:
            with contextlib.suppress(Exception):
                await self._mcp_registry.close()
        with contextlib.suppress(Exception):
            await self.coordinator._maybe_snapshot()
        with contextlib.suppress(Exception):
            await session_manager.cleanup(self.run_name)


def _error(text: str) -> ToolCallResult:
    return ToolCallResult(content=[{"type": "text", "text": text}], is_error=True)


def _image_block(image: ToolOutputImage) -> dict[str, Any] | None:
    url = getattr(image, "image_url", None) or ""
    if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
        return None
    header, data = url.split(",", 1)
    mime = header[5:].split(";", 1)[0] or "image/png"
    try:
        base64.b64decode(data[:64] + "=" * (-len(data[:64]) % 4))
    except ValueError:
        return None
    return {"type": "image", "data": data, "mimeType": mime}


def _to_content(result: Any) -> list[dict[str, Any]]:  # noqa: PLR0911 - one return per type.
    if result is None:
        return [{"type": "text", "text": ""}]
    if isinstance(result, str):
        return [{"type": "text", "text": result}]
    if isinstance(result, ToolOutputImage):
        block = _image_block(result)
        return [block] if block else [{"type": "text", "text": "[image could not be encoded]"}]
    if isinstance(result, ToolOutputText):
        return [{"type": "text", "text": result.text}]
    if isinstance(result, list):
        blocks: list[dict[str, Any]] = []
        for item in result:
            blocks.extend(_to_content(item))
        return blocks
    if isinstance(result, dict):
        if result.get("type") == "image" and isinstance(result.get("image_url"), str):
            block = _image_block(ToolOutputImage(image_url=result["image_url"]))
            if block:
                return [block]
        if result.get("type") == "text" and isinstance(result.get("text"), str):
            return [{"type": "text", "text": result["text"]}]
        return [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}]
    return [{"type": "text", "text": str(result)}]
