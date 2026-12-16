"""``strix-claude``: run Strix with Claude Code (your Claude plan) as the model.

Takes the same options as ``strix`` (targets, --instruction, --scan-mode,
--skills, -n, --resume, MCP and workspace options, ...) plus a few of its own,
prepares the run exactly as ``strix`` does, brings up the sandbox and the MCP
bridge, then starts the official ``claude`` CLI with:

* Strix's root system prompt (``--system-prompt-file``),
* a ``strix-agent`` sub-agent carrying Strix's sub-agent system prompt,
* the bridge as its only MCP server, and Stop/SubagentStop hooks that keep
  agents working until ``finish_scan`` / ``agent_finish``, as Strix does,
* only the Agent, WebSearch and WebFetch built-ins, so every action goes
  through the Strix sandbox.

Claude Code must already be installed and signed in (run ``claude`` once and
log in with your Claude account). Strix never touches the credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import uuid
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from strix.claude_bridge import prompts


logger = logging.getLogger("strix.claude_bridge")

_SESSION_FILE = "claude_session.json"
_WORKDIR_NAME = "claude-code"
_BUILTIN_TOOLS = ("Agent", "WebSearch", "WebFetch")
# Strix tools wait up to ~5 min (wait_for_agents) and exec_command yields well
# inside that; leave Claude Code room so it never cuts a call short.
_MCP_TOOL_TIMEOUT_MS = 30 * 60 * 1000
_MAX_MCP_OUTPUT_TOKENS = 40_000
_SUBAGENT_SPAWN_DEPTH = 4
# Headless runs: times Claude Code is resumed if it exits before finish_scan.
_HEADLESS_RELAUNCHES = 3


# ---------------------------------------------------------------- arguments


def _bridge_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    group = parser.add_argument_group("Claude Code options (strix-claude only)")
    group.add_argument("--claude-bin", default=os.environ.get("STRIX_CLAUDE_BIN", "claude"))
    group.add_argument(
        "--claude-model",
        default=os.environ.get("STRIX_CLAUDE_MODEL"),
        help="Model for the root agent (Claude Code --model, e.g. opus, sonnet). "
        "Default: Claude Code's own default for your plan.",
    )
    group.add_argument(
        "--subagent-model",
        default=os.environ.get("STRIX_CLAUDE_SUBAGENT_MODEL", "inherit"),
        help="Model for Strix sub-agents (sonnet, opus, haiku, or inherit). Default: inherit.",
    )
    group.add_argument(
        "--dedupe-model",
        default=os.environ.get("STRIX_CLAUDE_DEDUPE_MODEL", "sonnet"),
        help="Model for Strix's duplicate-report judge, run through 'claude -p'. Default: sonnet.",
    )
    group.add_argument(
        "--append-system-prompt",
        action="store_true",
        help="Append Strix's prompt to Claude Code's default system prompt instead of "
        "replacing it.",
    )
    group.add_argument(
        "--serve-only",
        action="store_true",
        help="Start the sandbox and bridge, print the claude command to run yourself, "
        "and wait (Ctrl+C to end the run).",
    )
    group.add_argument(
        "--claude-arg",
        action="append",
        default=[],
        metavar="ARG",
        help="Extra argument for the claude CLI (repeatable), e.g. --claude-arg=--effort=high",
    )
    return parser


def _parse(argv: list[str]) -> tuple[argparse.Namespace, argparse.Namespace]:
    bridge_parser = _bridge_parser()
    if any(a in ("-h", "--help") for a in argv):
        Console().print(
            "[bold]strix-claude[/] takes every [cyan]strix[/] option, plus:\n",
            markup=True,
        )
        bridge_parser.print_help()
        Console().print("\n[bold]strix options:[/]")
    bridge_opts, rest = bridge_parser.parse_known_args(argv)

    from strix.interface.cli_args import parse_arguments

    saved = sys.argv
    sys.argv = ["strix-claude", *rest]
    try:
        args = parse_arguments()
    finally:
        sys.argv = saved
    return bridge_opts, args


# ------------------------------------------------------------------ helpers


def _fail(title: str, message: str) -> None:
    text = Text()
    text.append(title, style="bold red")
    text.append("\n\n")
    text.append(message)
    Console().print(Panel(text, title="[bold white]STRIX + CLAUDE", border_style="red"))
    sys.exit(1)


def _quiet_console_logging(log_path: Path) -> None:
    """Keep every log line off the terminal, which Claude Code's UI owns."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("strix", "openai.agents", "uvicorn", "uvicorn.error", "mcp", "httpx"):
        target = logging.getLogger(name)
        for existing in list(target.handlers):
            if type(existing) is logging.StreamHandler:
                target.removeHandler(existing)
        if name in ("uvicorn", "uvicorn.error", "mcp", "httpx"):
            target.propagate = True


def _write_session_record(run_dir: Path, session_id: str) -> None:
    (run_dir / _SESSION_FILE).write_text(
        json.dumps({"claude_session_id": session_id}, indent=2), encoding="utf-8"
    )


def _read_session_id(run_dir: Path) -> str | None:
    with contextlib.suppress(OSError, ValueError, AttributeError):
        data = json.loads((run_dir / _SESSION_FILE).read_text(encoding="utf-8"))
        value = str(data.get("claude_session_id") or "")
        return value or None
    return None


def _agent_markdown(*, description: str, model: str, body: str) -> str:
    header = [
        "---",
        f"name: {prompts.SUBAGENT_TYPE}",
        f"description: {json.dumps(description)}",
    ]
    if model:
        header.append(f"model: {model}")
    header.append("---")
    return "\n".join(header) + "\n\n" + body.strip() + "\n"


def _resume_message(resume_instruction: str) -> str:
    text = (
        "This Strix scan was interrupted and is resuming. The sandbox container was "
        "recreated, so files that only existed inside it are gone; findings, notes, todos, "
        "coverage and threat models are restored. Sub-agents of the earlier session have "
        "stopped: call view_agent_graph, then re-spawn whatever work is still open, and "
        "continue the assessment until finish_scan."
    )
    if resume_instruction:
        text += f"\n\nNew instruction from the operator:\n{resume_instruction}"
    return text


# ------------------------------------------------------------- the run


class _Run:
    def __init__(self, opts: argparse.Namespace, args: argparse.Namespace) -> None:
        self.opts = opts
        self.args = args
        self.headless = bool(args.non_interactive)
        self.console = Console(stderr=False)

    def _scan_config(self) -> dict[str, Any]:
        args = self.args
        return {
            "scan_id": args.run_name,
            "targets": args.targets_info,
            "user_instructions": args.instruction or "",
            "run_name": args.run_name,
            "diff_scope": getattr(args, "diff_scope", {"active": False}),
            "scan_mode": getattr(args, "scan_mode", "deep"),
            "non_interactive": self.headless,
            "local_sources": getattr(args, "local_sources", None) or [],
            "workspace_files": getattr(args, "workspace_files", None) or [],
            "scope_mode": getattr(args, "scope_mode", "auto"),
            "skills": list(getattr(args, "skills", None) or []),
            "diff_base": getattr(args, "diff_base", None),
            "resume_instruction": getattr(args, "user_explicit_instruction", None) or "",
        }

    def _write_claude_files(self, scan: Any, server: Any, workdir: Path) -> dict[str, Path]:
        agents_dir = workdir / ".claude" / "agents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        model = "" if self.opts.subagent_model in ("", "inherit") else self.opts.subagent_model
        (agents_dir / f"{prompts.SUBAGENT_TYPE}.md").write_text(
            _agent_markdown(
                description=prompts.SUBAGENT_DESCRIPTION,
                model=model or "inherit",
                body=scan.subagent_system_prompt,
            ),
            encoding="utf-8",
        )
        root_prompt = workdir / "strix-root-system-prompt.md"
        root_prompt.write_text(scan.root_system_prompt, encoding="utf-8")
        mcp_config = workdir / "strix-mcp.json"
        mcp_config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        prompts.SERVER_NAME: {
                            "type": "http",
                            "url": server.mcp_url,
                            "headers": {"Authorization": f"Bearer {server.token}"},
                        }
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        mcp_config.chmod(0o600)
        hook = f'"{sys.executable}" -m strix.claude_bridge.hook'
        settings = workdir / "strix-claude-settings.json"
        settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "Stop": [{"hooks": [{"type": "command", "command": f"{hook} stop"}]}],
                        "SubagentStop": [
                            {"hooks": [{"type": "command", "command": f"{hook} subagent-stop"}]}
                        ],
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return {"root_prompt": root_prompt, "mcp_config": mcp_config, "settings": settings}

    def _claude_command(
        self, files: dict[str, Path], session_id: str, *, resume: bool, prompt: str
    ) -> list[str]:
        cmd = [self.opts.claude_bin]
        cmd += ["--resume", session_id] if resume else ["--session-id", session_id]
        prompt_flag = (
            "--append-system-prompt-file"
            if self.opts.append_system_prompt
            else "--system-prompt-file"
        )
        cmd += [prompt_flag, str(files["root_prompt"])]
        cmd += ["--mcp-config", str(files["mcp_config"]), "--strict-mcp-config"]
        cmd += ["--settings", str(files["settings"])]
        cmd += ["--tools", ",".join(_BUILTIN_TOOLS)]
        # "Task" is the older name of the Agent tool; allowing both covers either build.
        allowed = [f"mcp__{prompts.SERVER_NAME}", *_BUILTIN_TOOLS, "Task"]
        cmd += ["--allowedTools", ",".join(allowed)]
        cmd += list(self.opts.claude_arg)
        if self.opts.claude_model:
            cmd += ["--model", self.opts.claude_model]
        if self.headless:
            cmd += [
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-prompts",
                "none",
            ]
        else:
            cmd += ["--name", f"strix {self.args.run_name}"]
        # Last, after a fixed-arity option, so no variadic flag can swallow it.
        cmd.append(prompt)
        return cmd

    def _claude_env(self, server: Any) -> dict[str, str]:
        env = dict(os.environ)

        def at_least(key: str, floor: int) -> str:
            # A lower value already in the environment would cut Strix short
            # (a 5-minute wait_for_agents, nested sub-agents), so raise it.
            try:
                return str(max(int(env.get(key) or 0), floor))
            except ValueError:
                return str(floor)

        env.update(
            {
                "STRIX_BRIDGE_URL": server.base_url,
                "STRIX_BRIDGE_TOKEN": server.token,
                # Strix gives the model its whole toolset up front.
                "ENABLE_TOOL_SEARCH": env.get("ENABLE_TOOL_SEARCH", "false"),
                "MCP_TOOL_TIMEOUT": at_least("MCP_TOOL_TIMEOUT", _MCP_TOOL_TIMEOUT_MS),
                "MAX_MCP_OUTPUT_TOKENS": at_least("MAX_MCP_OUTPUT_TOKENS", _MAX_MCP_OUTPUT_TOKENS),
                "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": at_least(
                    "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH", _SUBAGENT_SPAWN_DEPTH
                ),
            }
        )
        return env

    async def run(self) -> int:  # noqa: PLR0912, PLR0915 - one linear run lifecycle.
        from strix.claude_bridge.claude_judge import install_dedupe_judge
        from strix.claude_bridge.scan import BridgeScan
        from strix.claude_bridge.server import BridgeServer
        from strix.claude_bridge.transcripts import find_session_transcript
        from strix.config import load_settings
        from strix.core.paths import run_dir_for
        from strix.interface.utils import format_vulnerability_report, read_workspace_files
        from strix.report.state import ReportState, set_global_report_state

        args = self.args
        run_dir = run_dir_for(args.run_name)
        run_dir.mkdir(parents=True, exist_ok=True)
        workdir = run_dir / _WORKDIR_NAME
        workdir.mkdir(parents=True, exist_ok=True)

        from strix.telemetry.logging import set_scan_id, setup_scan_logging

        teardown_logging = setup_scan_logging(run_dir)
        set_scan_id(args.run_name)
        if not self.headless:
            _quiet_console_logging(run_dir / "claude-bridge.log")

        scan_config = self._scan_config()
        report_state = ReportState(args.run_name)
        report_state.hydrate_from_run_dir()
        report_state.set_scan_config(scan_config)
        report_state.save_run_data()
        set_global_report_state(report_state)

        if self.headless:

            def show(report: dict[str, Any], *, updated: bool = False) -> None:
                title = str(report.get("id", "finding")).upper() + (" (updated)" if updated else "")
                self.console.print(
                    Panel(
                        format_vulnerability_report(report),
                        title=f"[bold red]{title}",
                        title_align="left",
                        border_style="red",
                    )
                )

            report_state.vulnerability_found_callback = show
            report_state.vulnerability_updated_callback = lambda r: show(r, updated=True)

        previous_session = _read_session_id(run_dir) if args.resume else None
        resume_session = bool(previous_session and find_session_transcript(previous_session))
        session_id = previous_session if resume_session else str(uuid.uuid4())
        assert session_id is not None
        _write_session_record(run_dir, session_id)

        install_dedupe_judge(
            claude_bin=self.opts.claude_bin,
            model=self.opts.dedupe_model or None,
            cwd=workdir / "judge",
        )

        scan = BridgeScan(
            scan_config=scan_config,
            run_name=args.run_name,
            image=load_settings().runtime.image,
            local_sources=getattr(args, "local_sources", None) or [],
            extra_files=read_workspace_files(getattr(args, "workspace_files", None)),
            interactive=not self.headless,
            session_id=session_id,
        )
        server = BridgeServer(scan)
        status = "stopped"
        exit_code = 0
        try:
            await server.start()
            with self.console.status("[bold cyan]Starting the Strix sandbox...", spinner="dots"):
                await scan.start()
            files = self._write_claude_files(scan, server, workdir)

            if args.resume:
                prompt = _resume_message(scan_config.get("resume_instruction") or "")
                if not resume_session:
                    prompt = f"{scan.root_task}\n\n{prompt}"
            else:
                prompt = scan.root_task
            cmd = self._claude_command(files, session_id, resume=resume_session, prompt=prompt)
            env = self._claude_env(server)

            if self.opts.serve_only:
                exit_code = await self._serve_only(cmd, env, workdir)
            elif self.headless:
                exit_code = await self._run_headless(cmd, env, workdir, run_dir)
                for attempt in range(_HEADLESS_RELAUNCHES):
                    if scan.finished or exit_code != 0:
                        break
                    from strix.claude_bridge.prompts import stop_nudge_root

                    active = await scan.coordinator.active_agents_except(scan.root_id)
                    nudge = stop_nudge_root(interactive=False, active_children=len(active))
                    self.console.print(
                        f"[dim]Claude Code stopped before finish_scan; resuming "
                        f"({attempt + 1}/{_HEADLESS_RELAUNCHES})[/]"
                    )
                    again = self._claude_command(files, session_id, resume=True, prompt=nudge)
                    exit_code = await self._run_headless(again, env, workdir, run_dir)
            else:
                exit_code = await self._run_interactive(cmd, env, workdir)
            status = "completed" if scan.finished else "stopped"
        except (KeyboardInterrupt, asyncio.CancelledError):
            status = "interrupted"
            raise
        except Exception:
            status = "failed"
            logger.exception("strix-claude run failed")
            raise
        finally:
            report_state.cleanup(status=status)
            with contextlib.suppress(Exception):
                await server.stop()
            with contextlib.suppress(Exception):
                await scan.close()
            teardown_logging()
        return exit_code

    async def _run_interactive(self, cmd: list[str], env: dict[str, str], workdir: Path) -> int:
        loop = asyncio.get_running_loop()
        # Ctrl+C belongs to Claude Code's UI while it runs.
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(signal.SIGINT, lambda: None)
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(workdir), env=env)
            return await proc.wait()
        finally:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(signal.SIGINT)

    async def _run_headless(
        self, cmd: list[str], env: dict[str, str], workdir: Path, run_dir: Path
    ) -> int:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(workdir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
        )
        assert proc.stdout is not None
        stream_log = (run_dir / "claude-stream.jsonl").open("a", encoding="utf-8")
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace")
                stream_log.write(text)
                stream_log.flush()
                self._render_event(text)
        except asyncio.CancelledError:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            raise
        finally:
            stream_log.close()
        return await proc.wait()

    def _render_event(self, line: str) -> None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "assistant":
            nested = event.get("parent_tool_use_id") is not None
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text") and not nested:
                    self.console.print(Text(str(block["text"]).strip()))
                elif block.get("type") == "tool_use":
                    name = str(block.get("name") or "")
                    short = name.removeprefix(prompts.TOOL_PREFIX)
                    agent = (block.get("input") or {}).get(prompts.AGENT_ID_ARG)
                    who = f" [{agent}]" if agent else (" [sub-agent]" if nested else "")
                    self.console.print(f"[dim]> {short}{who}[/]")
        elif kind == "result":
            self.console.print(
                f"[dim]Claude Code finished: {event.get('subtype')} "
                f"after {event.get('num_turns')} turns[/]"
            )

    async def _serve_only(self, cmd: list[str], env: dict[str, str], workdir: Path) -> int:
        exports = "\n".join(
            f"export {k}={json.dumps(env[k])}"
            for k in (
                "STRIX_BRIDGE_URL",
                "STRIX_BRIDGE_TOKEN",
                "ENABLE_TOOL_SEARCH",
                "MCP_TOOL_TIMEOUT",
                "MAX_MCP_OUTPUT_TOKENS",
                "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH",
            )
        )
        shown = " ".join(json.dumps(c) if " " in c or "\n" in c else c for c in cmd[:-1])
        prompt_file = workdir / "strix-initial-prompt.md"
        prompt_file.write_text(cmd[-1], encoding="utf-8")
        self.console.print(
            Panel(
                f"Bridge ready. In another terminal on this machine run:\n\n"
                f"cd {json.dumps(str(workdir))}\n{exports}\n"
                f'{shown} "$(cat strix-initial-prompt.md)"\n\n'
                "Press Ctrl+C here to end the run and remove the sandbox.",
                title="[bold white]STRIX + CLAUDE",
                border_style="#22c55e",
            )
        )
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return 0


# --------------------------------------------------------------------- main


_SEVERITY_ORDER = ("critical", "high", "medium", "low", "info", "none")


def _print_summary(args: argparse.Namespace, run_dir: Path, state: Any) -> None:
    completed = bool(state and state.run_record.get("status") == "completed")
    reports = list(getattr(state, "vulnerability_reports", None) or [])
    counts: dict[str, int] = {}
    for report in reports:
        severity = str(report.get("severity") or "unknown").lower()
        counts[severity] = counts.get(severity, 0) + 1
    order = [s for s in _SEVERITY_ORDER if s in counts] + sorted(
        s for s in counts if s not in _SEVERITY_ORDER
    )
    breakdown = ", ".join(f"{counts[s]} {s}" for s in order)

    text = Text()
    if completed:
        text.append("Penetration test completed", style="bold #22c55e")
    else:
        text.append("SESSION ENDED (scan not finished)", style="bold #eab308")
    targets = [str(t.get("original")) for t in args.targets_info]
    text.append("\n\nTarget         ", style="dim")
    text.append(", ".join(targets) if targets else "-")
    text.append("\nFindings       ", style="dim")
    text.append(f"{len(reports)}" + (f" ({breakdown})" if breakdown else ""))
    text.append("\nOutput         ", style="dim")
    text.append(str(run_dir), style="#60a5fa")
    text.append("\nView           ", style="dim")
    text.append(f"strix view {args.run_name}", style="#22c55e")
    if not completed:
        text.append("\nResume         ", style="dim")
        text.append(f"strix-claude --resume {args.run_name}", style="#22c55e")
    Console().print()
    Console().print(
        Panel(
            text,
            title="[bold white]STRIX + CLAUDE CODE",
            title_align="left",
            border_style="#22c55e" if completed else "#eab308",
            padding=(1, 2),
        )
    )


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    opts, args = _parse(sys.argv[1:])

    claude_bin = shutil.which(opts.claude_bin) or (
        opts.claude_bin if Path(opts.claude_bin).is_file() else None
    )
    if claude_bin is None:
        _fail(
            "CLAUDE CODE NOT FOUND",
            f"'{opts.claude_bin}' is not on PATH. Install Claude Code "
            "(https://code.claude.com), run 'claude' once and sign in with your Claude "
            "account, then try again. Use --claude-bin to point at another location.",
        )
    opts.claude_bin = claude_bin

    # Strix's duplicate-report judge needs a model name; it is answered by
    # 'claude -p' (see claude_judge). An explicit STRIX_DEDUPE_MODEL keeps its key.
    if not os.environ.get("STRIX_DEDUPE_MODEL"):
        os.environ["STRIX_DEDUPE_MODEL"] = f"claude-code/{opts.dedupe_model or 'default'}"

    if args.resume_picker or (args.resume is None and args.needs_setup):
        _fail(
            "TARGET NEEDED",
            "strix-claude has no start screen: pass --target/--target-list, or "
            "--resume <run-name> to continue a run.",
        )

    from strix.interface.environment import check_docker_installed, pull_docker_image
    from strix.interface.scan_setup import prepare_run

    check_docker_installed()
    pull_docker_image()
    try:
        prepare_run(args)
    except ValueError as exc:
        _fail("SCAN PREPARATION FAILED", str(exc))

    run = _Run(opts, args)
    try:
        exit_code = asyncio.run(run.run())
    except KeyboardInterrupt:
        exit_code = 130

    from strix.core.paths import run_dir_for
    from strix.interface.main import findings_fail_build
    from strix.report.state import get_global_report_state

    state = get_global_report_state()
    with contextlib.suppress(Exception):
        _print_summary(args, run_dir_for(args.run_name), state)
    if (
        args.non_interactive
        and exit_code == 0
        and state
        and findings_fail_build(state.vulnerability_reports, args.fail_on)
    ):
        sys.exit(2)
    sys.exit(0 if exit_code in (0, None) else 1)


if __name__ == "__main__":
    main()
