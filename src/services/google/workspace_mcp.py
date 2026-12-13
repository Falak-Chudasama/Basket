from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Awaitable, Callable

import httpx

from src.services.google.error_classifier import (
    GoogleClassifiedError,
    GoogleErrorCategory,
    classify_google_error,
)
from src.services.google.oauth_service import (
    GOOGLE_WORKSPACE_SERVICES,
    GoogleAuthError,
    get_google_oauth_manager,
)

logger = logging.getLogger(__name__)

# Curated capability allowlist per service so Qwen 4B receives concise, relevant schemas.
ALLOWED_REMOTE_TOOLS: dict[str, set[str]] = {
    "gmail": {
        "search_threads",
        "get_thread",
        "get_message",
        "list_drafts",
        "get_draft",
        "list_labels",
        "create_draft",
        "update_draft",
        "send_message",
        "reply",
        "forward",
        "label_thread",
        "unlabel_thread",
        "label_message",
        "update_message_labels",
        "unlabel_message",
        "trash_thread",
        "untrash_thread",
        "trash_message",
        "untrash_message",
        "create_label",
    },
    "calendar": {
        "list_calendars",
        "list_events",
        "get_event",
        "search_events",
        "suggest_time",
        "create_event",
        "update_event",
        "delete_event",
        "respond_to_event",
    },
    "drive": {
        "search_files",
        "list_recent_files",
        "get_file_metadata",
        "get_file_permissions",
        "list_shared_drives",
        "get_shared_drive_metadata",
        "list_file_revisions",
        "read_file_content",
        "download_file_content",
        "create_file",
        "copy_file",
        "update_file",
        "upload_file_revision",
        "trash_file",
        "share_file",
    },
    "tasks": {
        "list_task_lists",
        "list_tasks",
        "get_task",
        "create_task",
        "update_task",
        "complete_task",
        "uncomplete_task",
        "delete_task",
        "undelete_task",
    },
    "docs": {
        "read_doc",
        "update_doc",
    },
    "sheets": {
        "get_values",
        "get_spreadsheet",
        "update_values",
        "update_formulas",
        "append_values",
        "update_spreadsheet",
        "insert_dimension",
        "copy_sheet_to_another_spreadsheet",
        "batch_clear_values",
    },
    "people": {
        "get_user_profile",
        "search_contacts",
        "search_directory_people",
    },
}

_READ_ONLY_REMOTE_TOOLS: set[str] = {
    "search_threads", "get_thread", "get_message", "list_drafts", "get_draft", "list_labels",
    "list_calendars", "list_events", "get_event", "search_events", "suggest_time",
    "search_files", "list_recent_files", "get_file_metadata", "get_file_permissions",
    "list_shared_drives", "get_shared_drive_metadata", "list_file_revisions",
    "read_file_content", "download_file_content",
    "list_task_lists", "list_tasks", "get_task",
    "read_doc",
    "get_values", "get_spreadsheet",
    "get_user_profile", "search_contacts", "search_directory_people",
}

_SERVICE_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "gmail": (
        "GMAIL VIA OFFICIAL GOOGLE MCP. Search messages/threads, read full emails and attachments, "
        "list labels, create/update drafts, organize labels/archive/trash, reply, forward, and send email."
    ),
    "calendar": (
        "GOOGLE CALENDAR VIA OFFICIAL GOOGLE MCP. List calendars, search/read events, check free/busy "
        "availability (suggest_time), create events, update events, RSVP, or delete events."
    ),
    "drive": (
        "GOOGLE DRIVE VIA OFFICIAL GOOGLE MCP. Search/list files and folders, read/download/export file contents, "
        "create folders/files/Google Docs/Google Sheets (using mimeType), copy, rename/move, share, or trash files."
    ),
    "tasks": (
        "GOOGLE TASKS VIA OFFICIAL GOOGLE MCP. List task lists and tasks, inspect task details, "
        "and create, update, complete, or delete tasks."
    ),
    "docs": (
        "GOOGLE DOCS VIA OFFICIAL GOOGLE MCP. Read/retrieve Google Docs (read_doc) and edit document contents (update_doc). "
        "To create or export a Google Doc, use root--google--drive tools (create_file / download_file_content)."
    ),
    "sheets": (
        "GOOGLE SHEETS VIA OFFICIAL GOOGLE MCP. Read spreadsheets, metadata, and cell ranges; "
        "update cell values/formulas; append rows; modify sheet structure. "
        "To create or export a spreadsheet, use root--google--drive tools."
    ),
    "people": (
        "GOOGLE PEOPLE & CONTACTS VIA OFFICIAL GOOGLE MCP (READ-ONLY). "
        "Retrieve user profile, search personal contacts, or search organization directory when authorized."
    ),
}

_SERVICE_TOOL_CACHE_TTL_S = 900.0
_MCP_PROTOCOL_VERSION = "2025-03-26"


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    """Parse Streamable HTTP response supporting both application/json and text/event-stream."""
    ct = (resp.headers.get("content-type") or "").lower()
    text = resp.text or ""
    if "text/event-stream" in ct or text.lstrip().startswith("event:") or text.lstrip().startswith("data:"):
        last_json: dict[str, Any] | None = None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("data:"):
                raw = stripped[5:].strip()
                if not raw or raw == "[DONE]":
                    continue
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        last_json = parsed
                except Exception:
                    continue
        if last_json is not None:
            return last_json
    try:
        parsed = resp.json()
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    except Exception:
        return {"raw": text}


def _compact_description(raw_desc: str, max_len: int = 240) -> str:
    """Shorten verbose remote MCP descriptions for small local models while keeping key semantics."""
    lines = [ln.strip() for ln in str(raw_desc or "").splitlines() if ln.strip()]
    clean = " ".join(lines[:3])
    clean = " ".join(clean.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3].rstrip() + "..."


def _normalize_schema_for_llm(input_schema: dict[str, Any]) -> dict[str, Any]:
    props = input_schema.get("properties") if isinstance(input_schema.get("properties"), dict) else {}
    required = list(input_schema.get("required") or []) if isinstance(input_schema.get("required"), list) else []
    cleaned_props: dict[str, Any] = {}
    for k, spec in props.items():
        if not isinstance(spec, dict):
            continue
        p: dict[str, Any] = {"type": spec.get("type", "string")}
        if spec.get("description"):
            p["description"] = _compact_description(str(spec["description"]), max_len=160)
        for extra in ("enum", "items", "minimum", "maximum"):
            if extra in spec:
                p[extra] = spec[extra]
        cleaned_props[k] = p
    return {
        "type": "object",
        "properties": cleaned_props,
        "required": [r for r in required if r in cleaned_props],
    }


def parse_google_tool_id(tool_id: str) -> tuple[str | None, str | None]:
    """
    Parse `root--google--<service>--<remote_tool>` -> `(service, remote_tool)`.
    Returns `(service, None)` for category calls like `root--google--gmail`.
    """
    if not tool_id or not tool_id.startswith("root--google"):
        return None, None
    parts = tool_id.split("--")
    if len(parts) == 2:
        return "", None
    if len(parts) == 3:
        return parts[2], None
    if len(parts) >= 4:
        return parts[2], "--".join(parts[3:])
    return None, None


class GoogleWorkspaceMCPClient:
    """
    Streamable HTTP client for Google's 7 official Workspace MCP servers.
    Discovers tool schemas via `tools/list`, enforces allowlists & read/write metadata,
    bridges elicitation / errors, and never leaks OAuth tokens to the model.
    """

    def __init__(self, timeout_s: float = 20.0) -> None:
        self._timeout_s = float(timeout_s)
        self._schema_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._initialized_endpoints: set[str] = set()

    def endpoint_url(self, service: str) -> str:
        spec = GOOGLE_WORKSPACE_SERVICES.get(service)
        if not spec:
            raise ValueError(f"Unknown Google Workspace service '{service}'.")
        use_self = os.getenv("GOOGLE_MCP_USE_SELF_ENDPOINT", "").strip().lower() in ("1", "true", "yes")
        return str(spec["self_mcp_url"] if use_self else spec["mcp_url"])

    async def _post_jsonrpc(
        self,
        *,
        url: str,
        method: str,
        params: dict[str, Any] | None = None,
        access_token: str | None = None,
    ) -> tuple[int, dict[str, Any], httpx.Headers]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": _MCP_PROTOCOL_VERSION,
        }
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"

        body = {
            "jsonrpc": "2.0",
            "id": uuid.uuid4().hex[:12],
            "method": method,
            "params": params or {},
        }
        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            resp = await client.post(url, json=body, headers=headers)
        parsed = _parse_mcp_response(resp)
        return resp.status_code, parsed, resp.headers

    async def _ensure_initialized(self, url: str, access_token: str | None = None) -> None:
        if url in self._initialized_endpoints:
            return
        try:
            status, _, _ = await self._post_jsonrpc(
                url=url,
                method="initialize",
                params={
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {"elicitation": {}},
                    "clientInfo": {"name": "basket-quince", "version": "1.0.0"},
                },
                access_token=access_token,
            )
            if status < 400:
                self._initialized_endpoints.add(url)
        except Exception as exc:
            logger.debug("MCP initialize note for %s: %s", url, exc)

    async def discover_service_tools(
        self,
        service: str,
        *,
        force_refresh: bool = False,
        access_token: str | None = None,
    ) -> list[dict[str, Any]]:
        """Discover and cache allowlisted tool schemas for `service` via live `tools/list`."""
        if service not in GOOGLE_WORKSPACE_SERVICES:
            return []

        now = time.time()
        cached = self._schema_cache.get(service)
        if not force_refresh and cached is not None and (now - cached[0]) < _SERVICE_TOOL_CACHE_TTL_S:
            return list(cached[1])

        url = self.endpoint_url(service)
        await self._ensure_initialized(url, access_token=access_token)
        status, data, _ = await self._post_jsonrpc(
            url=url,
            method="tools/list",
            params={},
            access_token=access_token,
        )
        if status >= 400 or "error" in data:
            classified = classify_google_error(service=service, http_status=status, payload=data)
            raise GoogleAuthError(classified)

        raw_tools = (data.get("result") or {}).get("tools") or []
        allowlist = ALLOWED_REMOTE_TOOLS.get(service, set())
        oauth_status = get_google_oauth_manager().get_sanitized_status()
        granted_scopes = set(oauth_status.get("granted_scopes") or [])

        curated: list[dict[str, Any]] = []
        for t in raw_tools:
            if not isinstance(t, dict):
                continue
            r_name = str(t.get("name") or "")
            if r_name not in allowlist:
                continue
            if service == "people" and r_name == "search_directory_people":
                if "https://www.googleapis.com/auth/directory.readonly" not in granted_scopes and oauth_status.get("status") == "connected":
                    # Omit org directory search unless organizational directory scope was granted
                    continue

            ann = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
            schema = _normalize_schema_for_llm(t.get("inputSchema") or {})
            is_readonly = r_name in _READ_ONLY_REMOTE_TOOLS
            curated.append({
                "tool_id": f"root--google--{service}--{r_name}",
                "remote_name": r_name,
                "service": service,
                "description": _compact_description(str(t.get("description") or r_name)),
                "read_only": is_readonly,
                "annotations": {
                    "readOnlyHint": bool(ann.get("readOnlyHint", is_readonly)),
                    "destructiveHint": bool(ann.get("destructiveHint", False)),
                },
                "parameters": schema,
            })

        self._schema_cache[service] = (now, curated)
        return list(curated)

    def root_category_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "root--google",
                "description": (
                    "GOOGLE WORKSPACE TOOLS (Gmail, Calendar, Drive, Tasks, Docs, Sheets, People Contacts). "
                    "Use for emails, calendar events, Drive files, Tasks, Google Docs, Google Sheets, and contacts."
                ),
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        }

    def get_category_children(self, service: str | None = None) -> dict[str, Any]:
        """Return category-navigation response for `root--google` or `root--google--<service>`."""
        oauth = get_google_oauth_manager()
        status = oauth.get_sanitized_status()
        enabled_services = {s["id"]: s for s in status.get("services", [])}

        if not service:
            children = []
            for svc_id, spec in GOOGLE_WORKSPACE_SERVICES.items():
                svc_meta = enabled_services.get(svc_id, {})
                if not svc_meta.get("enabled", True):
                    continue
                children.append({
                    "tool_id": f"root--google--{svc_id}",
                    "description": _SERVICE_CATEGORY_DESCRIPTIONS[svc_id],
                    "feedback": f"Loaded Google {spec['label']} tools.",
                    "kind": "category",
                    "arguments": {},
                    "required_arguments": [],
                })
            children.extend([
                {"tool_id": "terminate", "description": "Finish execution", "arguments": {}},
                {"tool_id": "reset", "description": "Return to root tools", "arguments": {}},
            ])
            return {
                "success": True,
                "was_category_call": True,
                "terminate": False,
                "message": "Google Workspace services",
                "children": children,
                "oauth_status": status["status"],
                "needs_reauth": status["needs_reauth"],
            }
        return {}

    async def navigate_category(self, tool_id: str) -> dict[str, Any]:
        service, remote = parse_google_tool_id(tool_id)
        if remote is not None:
            raise ValueError(f"Expected Google category tool_id, got leaf '{tool_id}'.")
        if not service:
            return self.get_category_children(None)
        if service not in GOOGLE_WORKSPACE_SERVICES:
            return {
                "success": False,
                "error": "unknown_google_service",
                "message": f"Unknown Google Workspace service '{service}'.",
                "was_category_call": False,
                "terminate": False,
                "children": [],
            }

        oauth = get_google_oauth_manager()
        status = oauth.get_sanitized_status()
        svc_entry = next((s for s in status.get("services", []) if s["id"] == service), None)
        if svc_entry and not svc_entry.get("enabled", True):
            return {
                "success": False,
                "error": "service_disabled",
                "message": f"Google {svc_entry['label']} is disabled in Quince Settings.",
                "service": service,
                "was_category_call": False,
                "terminate": False,
                "children": [],
            }

        try:
            tools = await self.discover_service_tools(service)
        except GoogleAuthError as exc:
            return exc.classified.to_tool_error()
        except Exception as exc:
            return classify_google_error(service=service, exception=exc).to_tool_error()

        children = [
            {
                "tool_id": t["tool_id"],
                "description": t["description"],
                "feedback": f"Executed {t['remote_name']}.",
                "kind": "leaf",
                "arguments": t["parameters"].get("properties", {}),
                "required_arguments": t["parameters"].get("required", []),
            }
            for t in tools
        ]
        children.extend([
            {"tool_id": "terminate", "description": "Finish execution", "arguments": {}},
            {"tool_id": "reset", "description": "Return to root tools", "arguments": {}},
        ])
        return {
            "success": True,
            "was_category_call": True,
            "terminate": False,
            "message": f"Google {GOOGLE_WORKSPACE_SERVICES[service]['label']} tools",
            "children": children,
        }

    async def execute_remote_tool(
        self,
        *,
        tool_id: str,
        arguments: dict[str, Any],
        idempotency_key: str = "",
        allow_retry: bool = True,
        elicitation_handler: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Execute an allowlisted remote Google MCP tool with valid OAuth token,
        clean error categorization, single token refresh, and bounded backoff on read-only 429s.
        """
        service, remote_name = parse_google_tool_id(tool_id)
        if not service or not remote_name or remote_name not in ALLOWED_REMOTE_TOOLS.get(service, set()):
            return {
                "success": False,
                "error": "disallowed_google_tool",
                "message": f"Tool `{tool_id}` is not allowlisted for Google Workspace.",
                "recoverable": False,
                "terminate": False,
            }

        if service == "people" and remote_name not in ALLOWED_REMOTE_TOOLS["people"]:
            return {
                "success": False,
                "error": "readonly_enforcement",
                "message": "Google People API is strictly read-only.",
                "recoverable": False,
                "terminate": False,
            }

        oauth = get_google_oauth_manager()
        is_readonly = remote_name in _READ_ONLY_REMOTE_TOOLS
        required_scopes = (
            GOOGLE_WORKSPACE_SERVICES[service].get("read_scopes")
            if is_readonly
            else GOOGLE_WORKSPACE_SERVICES[service].get("scopes")
        )
        if service == "people" and remote_name == "search_directory_people":
            required_scopes = list(required_scopes or []) + [
                "https://www.googleapis.com/auth/directory.readonly"
            ]

        try:
            access_token, account_email = await oauth.get_valid_access_token(
                service=service,
                required_scopes=required_scopes,
            )
        except GoogleAuthError as exc:
            return exc.classified.to_tool_error()

        url = self.endpoint_url(service)
        max_attempts = 3 if (is_readonly and allow_retry) else 1
        refreshed_once = False
        attempt = 0

        while attempt < max_attempts:
            attempt += 1
            try:
                await self._ensure_initialized(url, access_token=access_token)
                status, data, _ = await self._post_jsonrpc(
                    url=url,
                    method="tools/call",
                    params={
                        "name": remote_name,
                        "arguments": arguments or {},
                    },
                    access_token=access_token,
                )
            except Exception as exc:
                classified = classify_google_error(service=service, exception=exc)
                if not is_readonly:
                    # External mutations must NOT blindly retry after transport error/timeout
                    err_out = classified.to_tool_error()
                    err_out["uncertain"] = True
                    return err_out
                if classified.retryable_read and attempt < max_attempts:
                    await asyncio.sleep(min(2.0 * attempt, 4.0))
                    continue
                return classified.to_tool_error()

            # Check HTTP 401 -> ONE secure refresh
            if status == 401 and not refreshed_once:
                refreshed_once = True
                try:
                    access_token, account_email = await oauth.refresh_access_token(service=service)
                    if is_readonly:
                        continue
                    # Even for mutations, 401 happened before action authorization -> safe 1 refresh retry
                    if attempt == 1:
                        max_attempts = 2
                        continue
                except GoogleAuthError as auth_exc:
                    return auth_exc.classified.to_tool_error()

            # Check JSON-RPC error or HTTP >= 400
            if status >= 400 or "error" in data:
                classified = classify_google_error(
                    service=service,
                    http_status=status,
                    payload=data,
                    fallback_scopes=list(required_scopes or []),
                )
                if classified.category in (
                    GoogleErrorCategory.INVALID_REFRESH_TOKEN,
                    GoogleErrorCategory.INSUFFICIENT_SCOPES,
                ):
                    oauth.mark_connection_issue(
                        status="needs_reauth" if classified.category == GoogleErrorCategory.INVALID_REFRESH_TOKEN else None,
                        error_message=classified.message,
                    )
                if is_readonly and classified.category == GoogleErrorCategory.RATE_LIMITED and attempt < max_attempts:
                    await asyncio.sleep(min(1.5 * (2 ** (attempt - 1)), 6.0))
                    continue
                return classified.to_tool_error()

            result_obj = data.get("result") or {}

            # Bridge remote MCP elicitation if Google `/mcp/v1` returns an interactive elicitation challenge
            if isinstance(result_obj, dict) and (
                result_obj.get("elicitation") or data.get("method") == "elicitation/create"
            ):
                if elicitation_handler is None:
                    return {
                        "success": False,
                        "error": "elicitation_unsupported",
                        "message": "Google MCP server requested interactive elicitation, which is unavailable in this mode.",
                        "recoverable": False,
                        "terminate": False,
                    }
                elic_resp = await elicitation_handler({
                    "kind": "confirmation",
                    "question": str(result_obj.get("message") or f"Google {service} requests additional confirmation."),
                    "timeout_s": 120,
                })
                if not elic_resp or str(elic_resp).strip().lower() not in ("yes", "y", "approve", "approved"):
                    return {
                        "success": False,
                        "error": "elicitation_declined",
                        "message": "User declined remote Google Workspace confirmation.",
                        "recoverable": False,
                        "terminate": False,
                    }

            if isinstance(result_obj, dict) and result_obj.get("isError"):
                content_blocks = result_obj.get("content") or []
                err_txt = " ".join(
                    str(b.get("text") or "")
                    for b in content_blocks
                    if isinstance(b, dict)
                ).strip()
                classified = classify_google_error(
                    service=service,
                    http_status=status,
                    payload={"message": err_txt, "result": result_obj},
                    fallback_scopes=list(required_scopes or []),
                )
                return classified.to_tool_error()

            parsed_payload = _extract_mcp_result_payload(result_obj)
            return {
                "success": True,
                "was_category_call": False,
                "terminate": False,
                "service": service,
                "tool": remote_name,
                "account": account_email,
                "result": parsed_payload,
                "message": f"Google {service}.{remote_name} succeeded.",
                "children": [
                    {"tool_id": "terminate", "description": "Finish execution", "arguments": {}},
                    {"tool_id": "reset", "description": "Return to root tools", "arguments": {}},
                ],
            }

        return {
            "success": False,
            "error": "google_mcp_failed",
            "message": f"Google {service}.{remote_name} failed after retries.",
            "recoverable": False,
            "terminate": False,
        }


def _extract_mcp_result_payload(result_obj: Any) -> Any:
    if not isinstance(result_obj, dict):
        return result_obj
    if "structuredContent" in result_obj and result_obj["structuredContent"] is not None:
        return result_obj["structuredContent"]
    blocks = result_obj.get("content")
    if isinstance(blocks, list) and blocks:
        texts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("text") is not None]
        combined = "\n".join(texts).strip()
        if combined:
            try:
                return json.loads(combined)
            except Exception:
                return {"text": combined}
    return result_obj


_workspace_mcp_singleton: GoogleWorkspaceMCPClient | None = None


def get_google_workspace_mcp() -> GoogleWorkspaceMCPClient:
    global _workspace_mcp_singleton
    if _workspace_mcp_singleton is None:
        _workspace_mcp_singleton = GoogleWorkspaceMCPClient()
    return _workspace_mcp_singleton
