from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.clients.quince_mcp import QuinceMCPClient


def _mcp_result(payload: dict | str, *, is_error: bool = False):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(
        is_error=is_error,
        content=[SimpleNamespace(text=text)],
    )


@pytest.mark.asyncio
async def test_quince_mcp_default_timeout_is_30s():
    client = QuinceMCPClient(url="", transport="stdio")
    assert client._call_timeout == 30.0


@pytest.mark.asyncio
async def test_quince_mcp_hung_call_times_out_cleanly():
    client = QuinceMCPClient(url="", transport="stdio", call_timeout=0.05)
    calls = 0

    class HangingClient:
        async def call_tool(self, name: str, arguments: dict):
            nonlocal calls
            calls += 1
            await asyncio.sleep(2.0)
            return _mcp_result({"success": True})

    client._client = HangingClient()

    result = await client.tool_call("root--browser--click", {"ref": "e1"})

    assert calls == 1  # must not blindly retry a hung browser/OS action
    assert result["success"] is False
    assert result["error"] == "mcp_timeout"
    assert result["recoverable"] is True
    assert result["terminate"] is False


@pytest.mark.asyncio
async def test_quince_mcp_is_error_non_json_returns_structured_error():
    client = QuinceMCPClient(url="", transport="stdio", call_timeout=1.0)

    class ErrorClient:
        async def call_tool(self, name: str, arguments: dict):
            return _mcp_result("Bridge disconnected unexpectedly", is_error=True)

    client._client = ErrorClient()

    result = await client.tool_call("root--browser--read-text", {})

    assert result["success"] is False
    assert result["error"] == "mcp_invalid_response"
    assert "Bridge disconnected" in result["message"]
    assert result["recoverable"] is True


@pytest.mark.asyncio
async def test_quince_mcp_session_active_lifecycle():
    client = QuinceMCPClient(url="", transport="stdio", call_timeout=1.0)

    class FakeClient:
        async def call_tool(self, name: str, arguments: dict):
            tid = arguments["tool_id"]
            if tid == "root":
                return _mcp_result({"success": True, "children": []})
            if tid == "root--browser":
                return _mcp_result({
                    "success": True,
                    "children": [],
                    "rtsi": {"state": "ENTRY", "max_hops": 10},
                })
            if tid == "terminate":
                return _mcp_result({"success": True, "terminate": True, "children": []})
            return _mcp_result({"success": True, "children": []})

    client._client = FakeClient()

    await client.get_root()
    assert client.session_active is False

    await client.tool_call("root--browser")
    assert client.session_active is True

    await client.tool_call("terminate")
    assert client.session_active is False
