"""MCP server exposing the personal-assistant tools to the Claude app (under your subscription).

Auto-discovers every tools/*.py that defines TOOL + run() — the SAME registry the API agent uses —
so adding a tool still means dropping one file in tools/. Run modes:
  - stdio (default): for Claude Desktop  ->  python mcp_server.py
  - http: for a remote connector (mobile) -> TRANSPORT=http python mcp_server.py   (then expose via Tailscale)
"""
import os
import json
import asyncio
import importlib
import pkgutil

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

import tools as tools_pkg


def load_tools():
    reg = {}
    for m in pkgutil.iter_modules([os.path.dirname(tools_pkg.__file__)]):
        if m.name.startswith("_"):
            continue
        mod = importlib.import_module(f"tools.{m.name}")
        if hasattr(mod, "TOOL") and hasattr(mod, "run"):
            reg[mod.TOOL["name"]] = (mod.TOOL, mod.run)
    return reg


REGISTRY = load_tools()
server = Server("personal-assistant")


@server.list_tools()
async def list_tools():
    return [
        types.Tool(name=t["name"], description=t["description"], inputSchema=t["input_schema"])
        for (t, _) in REGISTRY.values()
    ]


@server.call_tool()
async def call_tool(name, arguments):
    tool = REGISTRY.get(name)
    out = tool[1](arguments or {}) if tool else {"error": f"unknown tool {name}"}
    return [types.TextContent(type="text", text=json.dumps(out)[:12000])]


async def _stdio():
    async with stdio_server() as (r, w):
        await server.run(r, w, server.create_initialization_options())


def _run_http():
    """Remote transport for the mobile Claude app. Expose with Tailscale Funnel.
    If MCP_TOKEN is set, requires `Authorization: Bearer <token>` (recommended, since Funnel is public)."""
    import contextlib
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import Mount
    from starlette.responses import JSONResponse
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    token = os.environ.get("MCP_TOKEN")
    mgr = StreamableHTTPSessionManager(app=server, json_response=False, stateless=True)

    async def handle(scope, receive, send):
        if token:
            headers = dict(scope.get("headers") or [])
            if headers.get(b"authorization", b"").decode() != f"Bearer {token}":
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await mgr.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with mgr.run():
            yield

    app = Starlette(routes=[Mount("/mcp", app=handle)], lifespan=lifespan)
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("MCP_PORT", 9000)))


if __name__ == "__main__":
    if os.environ.get("TRANSPORT") == "http":
        _run_http()
    else:
        asyncio.run(_stdio())
