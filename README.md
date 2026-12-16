# vyuh-strix

Run [Strix](https://github.com/usestrix/strix), the open-source AI penetration-testing agent, on your **Claude Pro/Max plan through Claude Code**, with no API key.

Upstream Strix needs `STRIX_LLM` + `LLM_API_KEY` and makes the model calls itself. vyuh-strix adds a `strix-claude` command. It keeps all of Strix (Docker sandbox, Caido proxy, tools, skills, prompts, multi-agent graph, reports) and uses the official **Claude Code** CLI, signed in with your own Claude account, as the model. Strix's tools reach Claude Code through a local MCP server.

The plain `strix` command is unchanged and still works with an API key.

> vyuh-strix is an unofficial fork of [usestrix/strix](https://github.com/usestrix/strix), licensed under Apache-2.0. It is not affiliated with Strix or Anthropic. The upstream README is kept as [README.upstream.md](README.upstream.md).

---

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install (Kali / Debian / Ubuntu)](#install-kali--debian--ubuntu)
- [Quick start](#quick-start)
- [Usage](#usage)
- [Options](#options)
- [Output](#output)
- [What is identical to upstream, and what differs](#what-is-identical-to-upstream-and-what-differs)
- [Limits you should know](#limits-you-should-know)
- [Troubleshooting (Q&A)](#troubleshooting-qa)
- [Updating from upstream Strix](#updating-from-upstream-strix)
- [Development and tests](#development-and-tests)
- [Changes from upstream](#changes-from-upstream)
- [License](#license)

---

## How it works

```
strix-claude ──┬── prepares the run exactly like `strix` (targets, scope, skills, run dir)
               ├── starts the Strix Docker sandbox (+ Caido proxy)
               ├── starts a local MCP server: 127.0.0.1:<random port>, per-run bearer token
               └── launches `claude` (unmodified Claude Code, your login) with:
                     --system-prompt-file   Strix root system prompt (byte-identical to API mode)
                     .claude/agents/strix-agent.md   Strix sub-agent system prompt
                     --mcp-config           the bridge, as the only MCP server
                     --tools Agent,WebSearch,WebFetch   no host shell, no host file access
                     --settings             Stop / SubagentStop hooks
```

- Every command and file edit runs **inside the Strix sandbox** through Strix's own tools: `mcp__strix__exec_command`, `apply_patch`, the proxy tools, reporting, notes, todos, coverage, threat model, skills and agent-graph tools (43–44 tools).
- **Sub-agents:** `create_agent` registers a child in Strix's agent graph. The parent starts it as a Claude Code sub-agent of type `strix-agent`. `wait_for_agents`, `send_message_to_agent`, `stop_agent`, `view_agent_graph`, completion reports and inherited context all behave as in Strix. Messages are delivered in the next tool result (the "Inbox" section).
- **Hooks:** they keep each agent working until `finish_scan` (root) or `agent_finish` (sub-agent), the same nudge Strix's own loop gives. In headless mode the launcher also resumes Claude Code if it exits early.
- **Duplicate check:** Strix's duplicate-report judge, which normally calls the API model, runs as a separate tool-less `claude -p` call.
- **No credentials in Strix:** Strix never reads, stores or forwards your Claude credentials. Only Claude Code talks to Anthropic.

Why not reuse the Claude login token inside Strix? Anthropic's terms don't allow third-party tools to send requests with Free/Pro/Max credentials, and Anthropic enforces this on the server. Signing in to the unmodified Claude Code CLI yourself is allowed, so the tool is designed around that. See [Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance).

---

## Requirements

| Need | Check |
|------|-------|
| Linux (tested target: Kali), x64 or ARM64, 8 GB+ RAM recommended | `uname -m` |
| Docker, running, usable by your user | `docker ps` |
| Python 3.12+ | `python3 --version` |
| [uv](https://docs.astral.sh/uv/) | `uv --version` |
| Claude Code, signed in with a Pro/Max account | `claude --version` |
| git | `git --version` |

The free Claude plan doesn't include Claude Code.

---

## Install (Kali / Debian / Ubuntu)

```bash
# 1. Docker
sudo apt update && sudo apt install -y docker.io git curl
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"        # then log out and back in
docker ps                              # must work without sudo

# 2. uv (Python package manager)
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc                       # or open a new terminal

# 3. Claude Code (official installer) + sign in with your Claude account
curl -fsSL https://claude.ai/install.sh | bash
claude                                 # follow the browser login, then /exit
claude --version

# 4. vyuh-strix
git clone https://github.com/banshpalharsh/vyuh-strix.git
cd vyuh-strix
uv sync
uv run strix-claude --help
```

Optional: put the commands on your PATH so you don't need `uv run`:

```bash
uv tool install --editable .
strix-claude --help
```

The first scan pulls the Strix sandbox image (`ghcr.io/usestrix/strix-sandbox`, several GB). You can pull it ahead of time with `docker pull ghcr.io/usestrix/strix-sandbox:<tag>`; `strix-claude` prints the exact tag when it pulls.

---

## Quick start

```bash
cd vyuh-strix

# Interactive: Claude Code's UI opens as the Strix root agent; you can watch and chat
uv run strix-claude -t https://your-lab-app.local

# Headless: progress and findings print to the terminal
uv run strix-claude -n -t https://your-lab-app.local --scan-mode quick
```

On the first run in a new folder, Claude Code may ask you to trust the run folder (`strix_runs/<run>/claude-code`). Accept it.

Scan only targets you are authorised to test.

---

## Usage

`strix-claude` accepts **every `strix` option**. Common ones:

```bash
# Black-box web app, with instructions
uv run strix-claude -t https://staging.example.com \
  --instruction "Focus on IDOR and auth bypass. Test user: alice / Passw0rd!"

# White-box: local source code (mounted into the sandbox)
uv run strix-claude -t ./my-app

# Source + live app together
uv run strix-claude -t ./my-app -t https://staging.example.com

# GitHub repo
uv run strix-claude -t https://github.com/org/repo

# Long instructions from a file
uv run strix-claude -t https://app.example.com --instruction-file ./scope.md

# Preload specialist skills
uv run strix-claude -t https://api.example.com --skills idor,authentication_jwt,sql_injection

# Scan depth: quick | standard | deep (default deep)
uv run strix-claude -t https://app.example.com --scan-mode standard

# Headless for CI: exit code 2 when findings match --fail-on
uv run strix-claude -n -t ./app --scan-mode quick --fail-on high

# Pick models (Claude Code model names or aliases)
uv run strix-claude -t https://app.example.com --claude-model opus --subagent-model sonnet

# Continue an unfinished run (sandbox recreated; findings/notes/todos/coverage restored)
uv run strix-claude --resume <run-name>
uv run strix-claude --resume <run-name> --instruction "Now also test /admin"

# View results in the local web viewer (upstream command)
uv run strix view <run-name>
```

### Interactive vs headless

| | Interactive (default) | Headless (`-n`) |
|---|---|---|
| UI | Claude Code's terminal UI | Plain progress lines, finding panels |
| You can chat with the agent | Yes. The agent hands control back by calling `wait_for_user` | No |
| Early stop | Hook sends the agent back up to 3 times. You can always `/exit` | Hook sends it back up to 8 times, then the launcher resumes the session up to 3 times |
| Claude Code transcript | Claude Code session (resumable) | Also `strix_runs/<run>/claude-stream.jsonl` |

### Run the bridge and Claude Code separately

```bash
uv run strix-claude -t https://app.example.com --serve-only
```

This starts the sandbox and the bridge, then prints the exact `cd`, `export` and `claude ...` commands to run in another terminal on the same machine. Press Ctrl+C in the first terminal to end the run and remove the sandbox.

---

## Options

Options added by `strix-claude` (everything else comes from `strix`):

| Option | Env var | Default | Meaning |
|--------|---------|---------|---------|
| `--claude-bin PATH` | `STRIX_CLAUDE_BIN` | `claude` | Claude Code executable |
| `--claude-model M` | `STRIX_CLAUDE_MODEL` | Claude Code's default | Root agent model (`opus`, `sonnet`, `haiku` or full name) |
| `--subagent-model M` | `STRIX_CLAUDE_SUBAGENT_MODEL` | `inherit` | Model for Strix sub-agents |
| `--dedupe-model M` | `STRIX_CLAUDE_DEDUPE_MODEL` | `sonnet` | Model for Strix's duplicate-report judge (`claude -p`) |
| `--append-system-prompt` | | off | Append Strix's prompt to Claude Code's own instead of replacing it |
| `--serve-only` | | off | Start sandbox and bridge, print the `claude` command, wait |
| `--claude-arg ARG` | | none | Extra argument for `claude`, repeatable, e.g. `--claude-arg=--effort=high` |

Environment set for Claude Code by the launcher (a lower value already in your environment is raised to these minimums):

| Variable | Value | Why |
|----------|-------|-----|
| `ENABLE_TOOL_SEARCH` | `false` (unless you set it) | Strix gives the model its full toolset up front |
| `MCP_TOOL_TIMEOUT` | ≥ 1800000 ms | `wait_for_agents` can block for 5 min |
| `MAX_MCP_OUTPUT_TOKENS` | ≥ 40000 | Large tool outputs (Strix also bounds and spills them) |
| `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH` | ≥ 4 | Nested Strix sub-agents |

Upstream integrations still work: `EXA_API_KEY` / `PERPLEXITY_API_KEY` enable Strix's own `web_search`, and `~/.strix/mcp-servers.json` or `--mcp-config` connect your own MCP servers. `STRIX_TELEMETRY=0` turns off upstream Strix telemetry.

---

## Output

Same layout as upstream:

```
strix_runs/<run-name>/
├── run.json                         # run record, status, targets
├── vulnerabilities/vuln-0001.md …   # one file per finding
├── vulnerabilities.csv / vulnerabilities.json
├── findings.sarif                   # SARIF 2.1.0 for GitHub code scanning
├── penetration_test_report.md       # written by finish_scan
├── .state/                          # agents.json, notes, todos, coverage, threat models (resume)
├── claude_session.json              # Claude Code session id (resume)
├── claude-stream.jsonl              # headless only: raw Claude Code event stream
├── claude-bridge.log                # interactive only: bridge log (kept off the terminal)
└── claude-code/                     # generated Claude Code workspace
    ├── .claude/agents/strix-agent.md
    ├── strix-root-system-prompt.md
    ├── strix-mcp.json               # chmod 600, contains the per-run token
    └── strix-claude-settings.json   # hooks
```

---

## What is identical to upstream, and what differs

**Identical:** sandbox image and setup, Caido proxy, all Strix tools and their output bounding, skills, root and sub-agent system prompts (byte-identical, including the SDK sandbox instructions), scope handling, agent graph and statuses, reports, dedupe prompt, run artifacts, `strix view`, resume state, and the `--fail-on` exit codes.

**Different:**

| Area | Upstream (API key) | vyuh-strix (`strix-claude`) |
|------|-------------------|------------------------------|
| Model calls | Strix calls the API | Claude Code calls Anthropic with your plan |
| Agent loop | Strix's own loop | Claude Code's loop, with Strix prompts, tools and hooks |
| Billing / limits | Per-token, `--max-budget` | Your plan's usage limits. `--max-budget` and cost tracking don't apply |
| Context management | Strix compaction | Claude Code auto-compaction |
| Sub-agents | Strix processes | Claude Code sub-agents (`strix-agent`), registered in Strix's graph |
| Web research | `web_search` (Exa/Perplexity key) | Same with a key; otherwise Claude Code WebSearch/WebFetch |
| Action approvals | `STRIX_ACTION_APPROVALS` | Claude Code permissions (Strix setting still honoured) |
| UI | Strix TUI | Claude Code UI (interactive) or progress lines (`-n`) |

---

## Limits you should know

- **Usage limits.** A scan makes many model calls with large prompts (the root prompt alone is about 137k characters). On Pro, a `deep` scan can hit your limit mid-run. Use `--scan-mode quick` or `standard`, and `strix-claude --resume <run>` once the limit resets.
- **Claude's cyber safeguards.** These apply exactly as they do to the API. Individuals on Pro/Max can apply for the [Cyber Verification Program](https://support.claude.com/en/articles/14604842-cyber-verification-program) Defense Access tier at portal.anthropic.com/programs. Red Team Access (full offensive testing) is for organisations on Enterprise/API plans. Some legitimate requests may still be refused.
- **Claude Code runs on your host.** Only Agent, WebSearch and WebFetch are enabled in it; all interaction with the target goes through the Strix sandbox.
- **Not yet field-tested at scale.** The bridge is covered by automated tests with a local sandbox and a real MCP client. Run a quick scan against a lab target first.

---

## Troubleshooting (Q&A)

**Q: `CLAUDE CODE NOT FOUND`.**
A: Claude Code isn't on PATH. Run `claude --version`. If it's installed elsewhere: `uv run strix-claude --claude-bin /path/to/claude -t ...`.

**Q: Claude Code says I'm not logged in, or hooks are off.**
A: Run `claude`, sign in with your Pro/Max account, `/exit`, then retry. Claude Code disables hooks when it can't load your account settings.

**Q: Docker errors / `permission denied` on `/var/run/docker.sock`.**
A: `sudo usermod -aG docker "$USER"`, log out and back in, confirm with `docker ps`.

**Q: The agent stopped and Claude Code is waiting for me.**
A: Interactive mode hands control back when the agent calls `wait_for_user`, or after 3 early stops. Type `continue` or give it new instructions.

**Q: I hit my usage limit mid-scan.**
A: `/exit` Claude Code. Later run `uv run strix-claude --resume <run-name>`. Findings, notes, todos, coverage and the agent graph are restored. The sandbox is recreated, so files that only existed inside it are gone.

**Q: Sub-agents fail with "never started".**
A: The root must start each registered agent with the Agent tool (shown as `Task` in some Claude Code versions). Update Claude Code (`claude update`). Agents not started within 4 minutes are marked failed so the root doesn't wait forever.

**Q: Tool calls time out.**
A: The launcher raises `MCP_TOOL_TIMEOUT` to at least 30 minutes. If you start `claude` yourself (`--serve-only`), use the `export` lines it prints.

**Q: Where are the logs?**
A: `strix_runs/<run>/claude-bridge.log` (interactive), `strix_runs/<run>/claude-stream.jsonl` (headless), plus the upstream Strix logs in the run folder.

**Q: Can I still use an API key?**
A: Yes. `strix` is unchanged: `export STRIX_LLM=... LLM_API_KEY=...`, then `uv run strix -t ...`.

---

## Updating from upstream Strix

```bash
git remote add upstream https://github.com/usestrix/strix.git   # once
git fetch upstream
git merge upstream/main
uv sync
uv run pytest -q tests/test_claude_bridge.py
```

The bridge lives in `strix/claude_bridge/` and uses upstream's own building blocks (agent factory, coordinator, tools, runtime). If upstream changes those, the bridge test fails first.

---

## Development and tests

```bash
uv sync
uv run pytest -q tests/test_claude_bridge.py   # bridge end-to-end over real MCP (no Docker, no LLM)
uv run ruff check strix && uv run mypy strix/claude_bridge
make check-all                                  # full upstream checks
```

| File | Role |
|------|------|
| `strix/claude_bridge/launcher.py` | `strix-claude` CLI: run prep, Claude Code files, process handling |
| `strix/claude_bridge/scan.py` | Sandbox, coordinator, exact prompts, tool execution per agent, mailbox |
| `strix/claude_bridge/server.py` | Localhost MCP server (Streamable HTTP) and hook endpoints |
| `strix/claude_bridge/hook.py` | Claude Code Stop / SubagentStop hook |
| `strix/claude_bridge/prompts.py` | Harness notes appended to Strix's prompts |
| `strix/claude_bridge/claude_judge.py` | Duplicate-report judge via `claude -p` |
| `strix/claude_bridge/transcripts.py` | Inherited context from Claude Code transcripts |

---

## Changes from upstream

- Added `strix/claude_bridge/` and the `strix-claude` entry point.
- Added `tests/test_claude_bridge.py` and `docs/llm-providers/claude-code.mdx`.
- `pyproject.toml`: new script, explicit `mcp`, `starlette` and `uvicorn` dependencies (already pulled in transitively), lint exceptions for the bridge's lazy imports. `uv.lock` updated.
- This README. The upstream README is kept as `README.upstream.md`.

No existing Strix behaviour was changed.

---

## License

Apache License 2.0, same as upstream (see [LICENSE](LICENSE)). Unofficial fork, not affiliated with Strix (usestrix) or Anthropic. Test only systems you are authorised to test.
