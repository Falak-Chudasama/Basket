from __future__ import annotations
import asyncio
import json
from contextlib import AsyncExitStack
from typing import Any
from mcp import Client, StdioServerParameters

import logging
from src.core.configs import (
    PATH_TO_QUINCE,
    QUINCE_MCP_URL,
    QUINCE_MCP_TRANSPORT,
    QUINCE_MCP_CALL_TIMEOUT,
)
from src.schemas.QuinceMCPTool import QuinceTool

logger = logging.getLogger(__name__)


class QuinceMCPClient:
    """Async MCP client for Quince with hard per-call timeouts and structured error recovery."""

    def __init__(
        self,
        url: str = QUINCE_MCP_URL,
        transport: str = QUINCE_MCP_TRANSPORT,
        call_timeout: float = QUINCE_MCP_CALL_TIMEOUT,
    ) -> None:
        self._stack = AsyncExitStack()
        self._client: Client | None = None
        self._url = url
        self._transport = transport
        self._call_timeout = float(call_timeout)
        self.session_active: bool = False

        self._stdio_server = StdioServerParameters(
            command=str(
                PATH_TO_QUINCE
                / ".venv"
                / "Scripts"
                / "python.exe"
            ),
            args=[
                str(PATH_TO_QUINCE / "run_mcp.py"),
                "--transport",
                "stdio",
            ],
        )

    def _to_openai_tool(self, tool: Any):
        parameters = {
            "type": "object",
            "properties": {
                name: params
                for name, params in tool["arguments"].items()
            },
            "required": tool.get("required_arguments") or [],
        }

        return {
            "type": "function",
            "function": {
                "name": tool["tool_id"],
                "description": tool["description"],
                "parameters": parameters
            }
        }

    async def _get_tools(self):
        if self._client is None:
            await self.start()
        result = await asyncio.wait_for(
            self._client.list_tools(),
            timeout=self._call_timeout,
        )
        return result

    async def _tool_call(
        self,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
        timeout: float | None = None,
    ):
        effective_timeout = self._call_timeout if timeout is None else float(timeout)
        if self._client is None:
            await self.start()

        try:
            return await asyncio.wait_for(
                self._client.call_tool(
                    name="navigate",
                    arguments={
                        "tool_id": tool_id,
                        "arguments": arguments,
                    },
                ),
                timeout=effective_timeout,
            )
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            # Do not blindly retry hung browser/OS actions; let the caller handle timeout.
            raise
        except Exception as exc:
            logger.warning("MCP tool call failed (%s). Reconnecting...", exc)
            await self.stop()
            await self.start()
            return await asyncio.wait_for(
                self._client.call_tool(
                    name="navigate",
                    arguments={
                        "tool_id": tool_id,
                        "arguments": arguments,
                    },
                ),
                timeout=effective_timeout,
            )

    async def start(self) -> None:
        if self._client is not None:
            return

        # 1. Try Streamable HTTP if configured
        if self._transport == "streamable-http" and self._url:
            try:
                client = Client(self._url)
                self._client = await asyncio.wait_for(
                    self._stack.enter_async_context(client),
                    timeout=self._call_timeout,
                )
                logger.info("Connected to Quince MCP server via Streamable HTTP at %s", self._url)
                return
            except asyncio.CancelledError:
                await self.stop()
                raise
            except Exception as exc:
                logger.warning(
                    "Could not connect to Quince MCP at %s (%s). Falling back to stdio...",
                    self._url,
                    exc,
                )
                await self._stack.aclose()
                self._stack = AsyncExitStack()

        # 2. Fallback to stdio subprocess
        client = Client(self._stdio_server)
        self._client = await asyncio.wait_for(
            self._stack.enter_async_context(client),
            timeout=self._call_timeout,
        )
        logger.info("Started Quince MCP client via local stdio subprocess.")

    async def stop(self) -> None:
        self.session_active = False
        try:
            await self._stack.aclose()
        except Exception:
            pass
        finally:
            self._client = None
            self._stack = AsyncExitStack()

    async def get_root(self):
        return await self.tool_call(tool_id="root")

    async def get_bridge_status(self) -> dict[str, Any]:
        try:
            res = await self.tool_call("root--browser--bridge-status", timeout=3.0)
            result = res.get("result") if isinstance(res, dict) else None
            if isinstance(result, dict):
                return {
                    "connected": bool(result.get("connected", False)),
                    "state": str(result.get("state", "unknown")),
                }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Bridge status check failed: %s", exc)
        return {"connected": False, "state": "unreachable"}

    def get_openai_tools(self, result):
        tools = [
            self._to_openai_tool(tool)
            for tool in result["children"]
        ]

        return tools

    def _update_session_state(self, tool_id: str, parsed: dict[str, Any]) -> None:
        if tool_id in ("terminate", "root--chat") or parsed.get("terminate") is True:
            self.session_active = False
            return
        rtsi_meta = parsed.get("rtsi")
        if isinstance(rtsi_meta, dict):
            self.session_active = rtsi_meta.get("state") != "ENDED"
            return
        if tool_id != "root" and parsed.get("success", False):
            self.session_active = True

    async def tool_call(
        self,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = self._call_timeout if timeout is None else float(timeout)
        if tool_id not in ("root", "terminate", "root--chat"):
            self.session_active = True
        try:
            result = await self._tool_call(tool_id, arguments, timeout=effective_timeout)
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            logger.error("Quince MCP call '%s' timed out after %.1fs", tool_id, effective_timeout)
            if tool_id in ("terminate", "root--chat"):
                self.session_active = False
            return {
                "success": False,
                "error": "mcp_timeout",
                "message": f"Quince MCP call '{tool_id}' timed out after {effective_timeout:.1f}s.",
                "recoverable": True,
                "terminate": False,
                "children": [],
                "was_category_call": False,
            }

        raw_text = ""
        if getattr(result, "content", None):
            raw_text = getattr(result.content[0], "text", "") or ""

        try:
            parsed = json.loads(raw_text) if raw_text else {}
        except json.JSONDecodeError:
            parsed = {
                "success": False,
                "error": "mcp_invalid_response",
                "message": raw_text or "MCP tool returned non-JSON output.",
                "recoverable": True,
                "terminate": False,
                "children": [],
                "was_category_call": False,
            }

        if not isinstance(parsed, dict):
            parsed = {"success": not bool(getattr(result, "is_error", False)), "result": parsed}

        if getattr(result, "is_error", False):
            parsed.setdefault("success", False)
            parsed.setdefault("error", "mcp_tool_error")
            parsed.setdefault("recoverable", True)
            parsed.setdefault("terminate", False)

        self._update_session_state(tool_id, parsed)
        return parsed


quince_mcp = QuinceMCPClient()