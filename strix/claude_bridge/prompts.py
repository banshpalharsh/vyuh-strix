"""Harness notes appended to Strix's own prompts when Claude Code is the model.

Strix's system prompts are used unchanged. These blocks only say how Strix's
tool names, sub-agents and lifecycle map onto Claude Code, so the agent can
follow the Strix prompt literally.
"""

from __future__ import annotations


SERVER_NAME = "strix"
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"
SUBAGENT_TYPE = "strix-agent"
AGENT_ID_ARG = "agent_id"
AGENT_MARKER = "STRIX_AGENT_ID="


def _web_search_line(*, strix_web_search: bool) -> str:
    if strix_web_search:
        return (
            "- web_search and web_get_contents are Strix's own research tools "
            f"({TOOL_PREFIX}web_search, {TOOL_PREFIX}web_get_contents). Prefer them for "
            "security research; Claude Code's WebSearch and WebFetch are also available."
        )
    return (
        "- This run has no Strix web-search key, so the Strix web_search and "
        "web_get_contents tools are not offered. Use Claude Code's WebSearch for web "
        "research and WebFetch to read a page wherever the Strix prompt says web_search "
        "or web_get_contents. Never send target data, secrets or payloads to them."
    )


def _tools_block(*, strix_web_search: bool) -> str:
    return "\n".join(
        [
            "TOOLS",
            f"- Every Strix tool this prompt names (exec_command, write_stdin, apply_patch, "
            "view_image, think, load_skill, the todo, note, coverage, threat-model, proxy, "
            "reporting and MCP tools, create_agent, wait_for_agents, send_message_to_agent, "
            "stop_agent, view_agent_graph, agent_finish, finish_scan, ...) is available as "
            f"`{TOOL_PREFIX}<name>` with the same arguments and behaviour. Use them exactly as "
            "this prompt describes.",
            "- Every command and file edit happens inside the Strix sandbox container through "
            f"{TOOL_PREFIX}exec_command, {TOOL_PREFIX}write_stdin and {TOOL_PREFIX}apply_patch. "
            "You have no shell or file access on the operator's machine and do not need it.",
            _web_search_line(strix_web_search=strix_web_search),
            "- Strix tool results can end with an 'Inbox' section: messages from other agents "
            "(completion reports, instructions, questions) that arrived since your last call. "
            "Treat them exactly like the inter-agent messages this prompt describes.",
        ]
    )


def _subagent_launch_block(*, is_root: bool) -> str:
    who = "you" if is_root else "you (when the Agent tool is available to you)"
    return "\n".join(
        [
            "SUB-AGENTS",
            f"- create_agent registers a Strix sub-agent and returns its agent_id and a `launch` "
            f"object. A registered agent does nothing until {who} start it: in your very next "
            "message call the Agent tool (named Task in some Claude Code versions) with "
            f'subagent_type "{SUBAGENT_TYPE}", the description from `launch`,'
            f" prompt exactly `{AGENT_MARKER}<agent_id>`, and run_in_background "
            "true. When several agents are independent, register them all, then start them "
            "together in one message. If the Agent tool refuses background agents, start them "
            "without run_in_background, still together in one message.",
            "- After starting them, use wait_for_agents, send_message_to_agent, stop_agent and "
            "view_agent_graph exactly as this prompt describes. A sub-agent's completion report "
            "reaches you through wait_for_agents or your Inbox; the Agent tool's own return "
            "value is only a short echo of it.",
            "- With inherit_context true (the default) Strix hands the child your history so "
            "far as background, but still put everything the child needs (targets, credentials, "
            "what is mapped and covered) into `task`.",
            "- A registered agent that is never started is marked failed after a few minutes.",
        ]
    )


def root_harness_note(*, root_id: str, interactive: bool, strix_web_search: bool) -> str:
    if interactive:
        ending = (
            "- A reply without any tool call ends your turn in this harness. While you work, "
            "keep acting through tool calls. To hand control to the operator, write your "
            f"message as text, call {TOOL_PREFIX}wait_for_user, then end your turn. The scan "
            f"ends only when {TOOL_PREFIX}finish_scan succeeds; stopping at any other point "
            "without wait_for_user gets you sent back to work."
        )
    else:
        ending = (
            "- No operator is attached. A reply without any tool call ends your turn in this "
            "harness, so keep acting through tool calls. The scan ends only when "
            f"{TOOL_PREFIX}finish_scan succeeds; stopping earlier gets you sent back to work."
        )
    return "\n".join(
        [
            "<claude_code_harness>",
            "This Strix scan runs inside Claude Code. Everything above is your authoritative "
            "Strix system prompt; this block only maps it onto this harness.",
            "",
            _tools_block(strix_web_search=strix_web_search),
            f"- You are the root agent, agent_id `{root_id}`. You can leave out `agent_id` on "
            "Strix tool calls; it defaults to you.",
            "",
            _subagent_launch_block(is_root=True),
            "",
            "ENDING",
            ending,
            "</claude_code_harness>",
        ]
    )


def subagent_harness_note(*, strix_web_search: bool) -> str:
    return "\n".join(
        [
            "<claude_code_harness>",
            "You are a Strix sub-agent running as a Claude Code sub-agent. Everything above is "
            "your authoritative Strix system prompt; this block only maps it onto this harness.",
            "",
            "START",
            f"- Your first message is `{AGENT_MARKER}<id>`. Before anything else, call "
            f"{TOOL_PREFIX}get_agent_brief with agent_id set to that id. It returns your "
            "identity, your task, any inherited context and the specialized skills assigned to "
            "you. Treat it as the rest of your instructions.",
            f"- Pass `agent_id` with your id on EVERY {TOOL_PREFIX} call. It is how Strix "
            "attributes your todos, notes, processes, reports and messages to you, and how "
            "other agents reach you.",
            "",
            _tools_block(strix_web_search=strix_web_search),
            "",
            _subagent_launch_block(is_root=False),
            "",
            "ENDING",
            f"- You finish only by calling {TOOL_PREFIX}agent_finish. When it succeeds, reply "
            "with a one-paragraph summary and stop. A reply without a tool call before that "
            "does not finish you: you will be sent back to work.",
            "</claude_code_harness>",
        ]
    )


SUBAGENT_DESCRIPTION = (
    "Strix security sub-agent. Use ONLY for agents registered with mcp__strix__create_agent: "
    f"prompt must be exactly '{AGENT_MARKER}<agent_id>'."
)


def stop_nudge_root(*, interactive: bool, active_children: int) -> str:
    waiting = (
        f" {active_children} sub-agent(s) are still active: call {TOOL_PREFIX}wait_for_agents "
        "to collect their reports, or stop them first."
        if active_children
        else ""
    )
    if interactive:
        return (
            "The Strix scan is still running and you ended your turn without handing over. "
            f"Continue the assessment with tool calls.{waiting} If you need the operator, "
            f"write your message and call {TOOL_PREFIX}wait_for_user. When the assessment is "
            f"done, call {TOOL_PREFIX}finish_scan."
        )
    return (
        "The Strix scan is still running and no operator is attached. Continue the "
        f"assessment with tool calls.{waiting} The run ends only when "
        f"{TOOL_PREFIX}finish_scan succeeds."
    )


def stop_nudge_subagent(agent_id: str) -> str:
    return (
        f"You are Strix agent {agent_id} and have not called {TOOL_PREFIX}agent_finish yet. "
        f'Continue your task with tool calls (agent_id="{agent_id}"), then call '
        f"{TOOL_PREFIX}agent_finish with your result_summary, findings and open_items."
    )
