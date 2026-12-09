"""Unit tests for the TrainingPeaks HTTP shim (`tp_mcp.shim`).

Guarded on `fastapi` because the shim runtime deps are installed in the
container Dockerfile rather than the base package's `[dev]` extra.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

pytest.importorskip("fastapi")

from fastapi.responses import StreamingResponse

from tp_mcp import shim


@pytest.fixture(autouse=True)
def _reset_shim_globals():
    yield
    shim.mcp_proxy_proc = None
    shim.proxy_client = None


class TestBuildProxyCmd:
    def test_defaults_to_stateless_and_pass_environment(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TP_MCP_STATELESS", None)
            cmd = shim._build_proxy_cmd()
        assert "--pass-environment" in cmd
        assert "--stateless" in cmd
        assert cmd[-3:] == ["--", "tp-mcp", "serve"]

    @pytest.mark.parametrize("value", ["false", "0", "no", "FALSE"])
    def test_stateless_can_be_disabled_via_env(self, value: str):
        with patch.dict(os.environ, {"TP_MCP_STATELESS": value}):
            cmd = shim._build_proxy_cmd()
        assert "--stateless" not in cmd
        assert "--pass-environment" in cmd


class TestReverseProxy:
    async def test_returns_503_before_client_initialised(self):
        shim.proxy_client = None
        req = Mock(method="POST", headers={}, query_params="", body=AsyncMock(return_value=b"{}"))
        resp = await shim.reverse_proxy(req, "mcp")
        assert resp.status_code == 503

    async def test_returns_502_when_upstream_unreachable(self):
        client = AsyncMock(spec=httpx.AsyncClient)
        client.build_request = Mock(return_value=Mock())
        client.send = AsyncMock(side_effect=httpx.ConnectError("refused"))
        shim.proxy_client = client

        req = Mock(
            method="POST",
            headers={"host": "tp-mcp.example"},
            query_params="",
            body=AsyncMock(return_value=b"{}"),
        )
        resp = await shim.reverse_proxy(req, "mcp")
        assert resp.status_code == 502

    async def test_sse_stream_uses_shared_client_and_closes_response_in_background(self):
        upstream_resp = Mock(spec=httpx.Response)
        upstream_resp.status_code = 200
        upstream_resp.headers = httpx.Headers({"content-type": "text/event-stream"})
        upstream_resp.aclose = AsyncMock()

        async def _chunks():
            yield b"event: message\ndata: {}\n\n"

        upstream_resp.aiter_raw = _chunks

        client = AsyncMock(spec=httpx.AsyncClient)
        client.build_request = Mock(return_value=Mock())
        client.send = AsyncMock(return_value=upstream_resp)
        shim.proxy_client = client

        req = Mock(method="GET", headers={}, query_params="", body=AsyncMock(return_value=b""))
        resp = await shim.reverse_proxy(req, "mcp")

        assert isinstance(resp, StreamingResponse)
        assert resp.background is not None
        # Shared client must NOT be closed per request.
        client.aclose.assert_not_awaited()
        chunks = [chunk async for chunk in resp.body_iterator]
        assert chunks == [b"event: message\ndata: {}\n\n"]
        await resp.background()
        upstream_resp.aclose.assert_awaited_once()

    async def test_non_sse_response_uses_aread_and_closes_response(self):
        upstream_resp = Mock(spec=httpx.Response)
        upstream_resp.status_code = 200
        upstream_resp.headers = httpx.Headers({"content-type": "application/json"})
        upstream_resp.content = b'{"ok":true}'
        upstream_resp.aread = AsyncMock()
        upstream_resp.aclose = AsyncMock()

        client = AsyncMock(spec=httpx.AsyncClient)
        client.build_request = Mock(return_value=Mock())
        client.send = AsyncMock(return_value=upstream_resp)
        shim.proxy_client = client

        req = Mock(method="POST", headers={}, query_params="", body=AsyncMock(return_value=b"{}"))
        resp = await shim.reverse_proxy(req, "mcp")

        assert resp.status_code == 200
        assert resp.body == b'{"ok":true}'
        upstream_resp.aread.assert_awaited_once()
        upstream_resp.aclose.assert_awaited_once()
        client.aclose.assert_not_awaited()
