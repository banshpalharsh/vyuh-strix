"""Run Strix with Claude Code as the model, on a Claude subscription, over MCP.

Strix normally calls an LLM API itself (``STRIX_LLM`` + ``LLM_API_KEY``). This
package keeps every other part of Strix — the Docker sandbox, Caido proxy,
tools, skills, prompts, multi-agent graph, reporting and run artifacts — and
hands the model role to the official, unmodified Claude Code CLI, signed in
with the user's own Claude plan:

* :mod:`strix.claude_bridge.scan` brings up the scan exactly as
  :func:`strix.core.runner.run_strix_scan` does, minus the LLM, and runs
  Strix's own tool implementations on behalf of Claude Code agents.
* :mod:`strix.claude_bridge.server` exposes those tools to Claude Code as an
  MCP server on localhost, plus the endpoints its hooks call.
* :mod:`strix.claude_bridge.launcher` is the ``strix-claude`` command: it
  prepares the run like ``strix`` does, starts the bridge, and launches
  ``claude`` with Strix's own system prompts, sub-agent definition and hooks.

Strix never sees or stores Claude credentials: Claude Code signs in through
Anthropic's own flow and talks to Anthropic itself.
"""
