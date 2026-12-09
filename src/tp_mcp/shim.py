from __future__ import annotations

import os
import subprocess
import sys

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

app = FastAPI()

PORT = 8000
PROXY_PORT = 8001
PROXY_URL = f"http://127.0.0.1:{PROXY_PORT}"

# Global references to the mcp-proxy process and shared upstream HTTP client.
mcp_proxy_proc: subprocess.Popen[bytes] | None = None
proxy_client: httpx.AsyncClient | None = None


def _build_proxy_cmd() -> list[str]:
    """Build the mcp-proxy command line.

    --pass-environment is required: the mcp SDK's stdio_client only forwards a
    minimal env (PATH, HOME, etc.) to the spawned server by default, which
    silently drops TP_AUTH_COOKIE before it reaches `tp-mcp serve`.

    --stateless defaults to enabled so mcp-proxy does not keep an unbounded
    StreamableHTTPSessionManager dict in RAM (mcp-proxy 0.12 sets
    session_idle_timeout=None, leaking every unclosed session until OOM).
    Set TP_MCP_STATELESS=false to opt back into stateful sessions.
    """
    stateless = os.environ.get("TP_MCP_STATELESS", "true").strip().lower() in (
        "true",
        "1",
        "yes",
    )
    cmd = [
        "mcp-proxy",
        f"--port={PROXY_PORT}",
        "--host=127.0.0.1",
        "--pass-environment",
    ]
    if stateless:
        cmd.append("--stateless")
    cmd.extend(["--", "tp-mcp", "serve"])
    return cmd


@app.on_event("startup")
async def startup_event():
    global mcp_proxy_proc, proxy_client
    cmd = _build_proxy_cmd()
    print(f"Starting mcp-proxy: {' '.join(cmd)}")
    mcp_proxy_proc = subprocess.Popen(
        cmd,
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    # Single long-lived client, not `async with AsyncClient()` per request:
    # a per-request context manager closes the upstream socket the instant
    # reverse_proxy returns StreamingResponse, before Starlette drains
    # resp.aiter_raw(), raising httpx.ReadError on every SSE stream.
    proxy_client = httpx.AsyncClient(base_url=PROXY_URL, timeout=120.0)


@app.on_event("shutdown")
async def shutdown_event():
    global mcp_proxy_proc, proxy_client
    if proxy_client is not None:
        await proxy_client.aclose()
        proxy_client = None
    if mcp_proxy_proc is not None:
        print("Terminating mcp-proxy...")
        mcp_proxy_proc.terminate()
        mcp_proxy_proc.wait()
        mcp_proxy_proc = None


@app.get("/health")
async def health():
    global mcp_proxy_proc
    if mcp_proxy_proc is None or mcp_proxy_proc.poll() is not None:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": "mcp-proxy is not running"},
        )
    return {"status": "ok", "service": "tp-mcp-shim"}


@app.get("/.well-known/oauth-protected-resource")
async def protected_resource_metadata():
    resource_url = os.environ.get(
        "TP_MCP_RESOURCE_URL", "https://tp.mcp.pirozhenko.me"
    )
    auth_server_url = os.environ.get(
        "TP_MCP_AUTH_SERVER_URL", "https://auth.pirozhenko.me"
    )
    return {
        "resource": resource_url,
        "authorization_servers": [auth_server_url],
    }


@app.api_route("/mcp-unauthorized", methods=["GET", "POST", "DELETE"])
async def mcp_unauthorized():
    resource_url = os.environ.get(
        "TP_MCP_RESOURCE_URL", "https://tp.mcp.pirozhenko.me"
    )
    return JSONResponse(
        status_code=401,
        headers={
            "WWW-Authenticate": (
                'Bearer error="invalid_token", '
                f'resource_metadata="{resource_url}/.well-known/oauth-protected-resource"'
            )
        },
        content={
            "error": "unauthorized",
            "error_description": "Bearer token required",
        },
    )


# Reverse proxy all other requests to mcp-proxy
@app.api_route(
    "/{path:path}",
    methods=["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS"],
)
async def reverse_proxy(request: Request, path: str):
    client = proxy_client
    if client is None:
        return JSONResponse(
            status_code=503,
            content={"status": "starting", "message": "proxy not initialised"},
        )

    url = f"/{path}"
    if request.query_params:
        url += f"?{request.query_params}"

    req_headers = dict(request.headers)
    # Remove host header to avoid routing confusion in localhost
    req_headers.pop("host", None)

    req_body = await request.body()

    proxy_req = client.build_request(
        method=request.method,
        url=url,
        headers=req_headers,
        content=req_body,
    )

    try:
        resp = await client.send(proxy_req, stream=True)
    except httpx.HTTPError as exc:
        return JSONResponse(
            status_code=502,
            content={"status": "error", "message": f"mcp-proxy unreachable: {exc}"},
        )

    # If it's an SSE response, return a StreamingResponse and close *only* this
    # response's stream once finished -- the shared client stays open.
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        return StreamingResponse(
            resp.aiter_raw(),
            status_code=resp.status_code,
            headers=dict(resp.headers),
            background=BackgroundTask(resp.aclose),
        )

    # httpx.Response.read() is the sync-client method; a response obtained via
    # AsyncClient.send(..., stream=True) must be drained with aread() and closed.
    try:
        await resp.aread()
        content = resp.content
        status_code = resp.status_code
        headers = dict(resp.headers)
    finally:
        await resp.aclose()
    return Response(
        content=content,
        status_code=status_code,
        headers=headers,
    )
