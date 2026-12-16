"""Localhost MCP server that serves a :class:`BridgeScan` to Claude Code.

One Streamable-HTTP endpoint (``/mcp``) carries the Strix tools; a few plain
JSON endpoints serve the Claude Code hooks (``/hook/*``) and a status probe.
Everything listens on 127.0.0.1 only and requires a per-run bearer token.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import itertools
import logging
import secrets
import socket
from typing import TYPE_CHECKING, Any

import uvicorn
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from strix.claude_bridge.prompts import SERVER_NAME
from strix.claude_bridge.scan import PROGRESS_INTERVAL_S


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from starlette.requests import Request
    from starlette.types import Receive, Scope, Send

    from strix.claude_bridge.scan import BridgeScan, ToolCallResult


logger = logging.getLogger(__name__)

_INSTRUCTIONS = (
    "Strix penetration-testing tools for the current Strix scan. Every command runs in the "
    "Strix sandbox. Sub-agents pass their agent_id on every call."
)


def _content_blocks(result: ToolCallResult) -> list[types.ContentBlock]:
    blocks: list[types.ContentBlock] = []
    for item in result.content:
        if item.get("type") == "image":
            blocks.append(
                types.ImageContent(type="image", data=item["data"], mimeType=item["mimeType"])
            )
        else:
            blocks.append(types.TextContent(type="text", text=str(item.get("text", ""))))
    return blocks


def build_mcp_server(scan: BridgeScan) -> Server[Any, Any]:
    server: Server[Any, Any] = Server(SERVER_NAME, instructions=_INSTRUCTIONS)

    @server.list_tools()  # type: ignore[no-untyped-call,untyped-decorator]
    async def _list_tools() -> list[types.Tool]:
        await scan.wait_ready()
        return [
            types.Tool(
                name=spec["name"],
                description=spec["description"],
                inputSchema=spec["inputSchema"],
            )
            for spec in scan.list_tools()
        ]

    @server.call_tool(validate_input=False)  # type: ignore[untyped-decorator]
    async def _call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        await scan.wait_ready()
        keepalive: asyncio.Task[None] | None = None
        with contextlib.suppress(LookupError, AttributeError):
            ctx = server.request_context
            token = ctx.meta.progressToken if ctx.meta is not None else None
            if token is not None:
                keepalive = asyncio.create_task(_keepalive(ctx.session, token, name))
        try:
            result = await scan.call_tool(name, arguments)
        finally:
            if keepalive is not None:
                keepalive.cancel()
                with contextlib.suppress(BaseException):
                    await keepalive
        return types.CallToolResult(content=_content_blocks(result), isError=result.is_error)

    return server


async def _keepalive(session: Any, token: str | int, name: str) -> None:
    for step in itertools.count(1):
        await asyncio.sleep(PROGRESS_INTERVAL_S)
        with contextlib.suppress(Exception):
            await session.send_progress_notification(
                token, progress=float(step), message=f"{name} still running"
            )


class _OwnSignalsServer(uvicorn.Server):
    """uvicorn without its signal capture: the launcher (and Claude Code) own Ctrl+C."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class BridgeServer:
    """Serves one scan on 127.0.0.1 with a random port and bearer token."""

    def __init__(self, scan: BridgeScan, *, port: int = 0) -> None:
        self.scan = scan
        self.token = secrets.token_urlsafe(32)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self.port = int(self._sock.getsockname()[1])
        self._uvicorn: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp"

    def _authorized(self, headers: Any) -> bool:
        supplied = str(headers.get("authorization") or "")
        return hmac.compare_digest(supplied, f"Bearer {self.token}")

    def _app(self) -> Starlette:
        mcp_server = build_mcp_server(self.scan)
        allowed = [f"127.0.0.1:{self.port}", f"localhost:{self.port}"]
        manager = StreamableHTTPSessionManager(
            app=mcp_server,
            json_response=False,
            stateless=False,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=allowed,
                allowed_origins=[f"http://{h}" for h in allowed],
            ),
        )

        authorized = self._authorized

        class _McpEndpoint:
            """Raw ASGI endpoint, so ``/mcp`` is served as-is (a Mount would redirect)."""

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
                if not authorized(headers):
                    await Response("unauthorized", status_code=401)(scope, receive, send)
                    return
                await manager.handle_request(scope, receive, send)

        handle_mcp = _McpEndpoint()

        async def status(request: Request) -> Response:
            if not self._authorized(request.headers):
                return Response("unauthorized", status_code=401)
            return JSONResponse(await self.scan.status())

        async def hook_stop(request: Request) -> Response:
            if not self._authorized(request.headers):
                return Response("unauthorized", status_code=401)
            nudge = await self.scan.on_root_stop()
            return JSONResponse({"decision": "block", "reason": nudge} if nudge else {})

        async def hook_subagent_stop(request: Request) -> Response:
            if not self._authorized(request.headers):
                return Response("unauthorized", status_code=401)
            payload = await request.json()
            agent_id = str(payload.get("strix_agent_id") or "")
            nudge = await self.scan.on_subagent_stop(agent_id) if agent_id else None
            return JSONResponse({"decision": "block", "reason": nudge} if nudge else {})

        @contextlib.asynccontextmanager
        async def lifespan(_app: Starlette) -> AsyncIterator[None]:
            async with manager.run():
                yield

        return Starlette(
            routes=[
                Route("/mcp", endpoint=handle_mcp, methods=["GET", "POST", "DELETE"]),
                Route("/status", status, methods=["GET"]),
                Route("/hook/stop", hook_stop, methods=["POST"]),
                Route("/hook/subagent-stop", hook_subagent_stop, methods=["POST"]),
            ],
            lifespan=lifespan,
        )

    async def start(self) -> None:
        config = uvicorn.Config(
            self._app(),
            log_level="warning",
            lifespan="on",
            timeout_graceful_shutdown=3,
            access_log=False,
        )
        self._uvicorn = _OwnSignalsServer(config)
        self._sock.listen(128)
        self._sock.settimeout(0.0)  # non-blocking, as asyncio needs
        self._task = asyncio.create_task(self._uvicorn.serve(sockets=[self._sock]))
        while not self._uvicorn.started:
            if self._task.done():
                await self._task
                raise RuntimeError("bridge server stopped during startup")
            await asyncio.sleep(0.05)
        logger.info("Strix bridge listening on %s", self.mcp_url)

    async def stop(self) -> None:
        if self._uvicorn is not None:
            self._uvicorn.should_exit = True
        if self._task is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._task, 10)
        with contextlib.suppress(OSError):
            self._sock.close()
