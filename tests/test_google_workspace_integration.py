from __future__ import annotations

import json
import sys
import time
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from src.services.google import error_classifier as ec
from src.services.google import oauth_service as os_mod
from src.services.google import workspace_mcp as wm_mod


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    def create_index(self, *args: Any, **kwargs: Any) -> str:
        return "idx"

    def _matches(self, doc: dict[str, Any], filt: dict[str, Any]) -> bool:
        for k, v in filt.items():
            if doc.get(k) != v:
                return False
        return True

    def insert_one(self, doc: dict[str, Any]) -> None:
        self.docs.append(dict(doc))

    def find_one(self, filt: dict[str, Any]) -> dict[str, Any] | None:
        for d in self.docs:
            if self._matches(d, filt):
                return dict(d)
        return None

    def find_one_and_delete(self, filt: dict[str, Any]) -> dict[str, Any] | None:
        for idx, d in enumerate(self.docs):
            if self._matches(d, filt):
                return self.docs.pop(idx)
        return None

    def update_one(self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False) -> None:
        set_fields = dict(update.get("$set") or {})
        for d in self.docs:
            if self._matches(d, filt):
                d.update(set_fields)
                return
        if upsert:
            new_doc = dict(filt)
            new_doc.update(set_fields)
            self.docs.append(new_doc)


class _FakeDb:
    def __init__(self) -> None:
        self.cols: dict[str, _FakeCollection] = {}

    def __getitem__(self, name: str) -> _FakeCollection:
        if name not in self.cols:
            self.cols[name] = _FakeCollection()
        return self.cols[name]


@pytest.fixture
def fake_google_env(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeDb, os_mod.GoogleOAuthManager]:
    db = _FakeDb()
    monkeypatch.setattr(os_mod, "get_db", lambda *_args, **_kwargs: db)
    monkeypatch.setattr(os_mod, "GOOGLE_CLIENT_ID", "test-client-id.apps.googleusercontent.com")
    monkeypatch.setattr(os_mod, "GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(os_mod, "GOOGLE_REDIRECT_URI", "http://localhost:10010/user/auth/callback")
    mgr = os_mod.GoogleOAuthManager(fernet=Fernet(Fernet.generate_key()))
    monkeypatch.setattr(os_mod, "_oauth_manager", mgr)
    monkeypatch.setattr(os_mod, "get_google_oauth_manager", lambda: mgr)
    monkeypatch.setattr(wm_mod, "get_google_oauth_manager", lambda: mgr)
    return db, mgr


def test_oauth_url_pkce_and_csrf_replay_rejected(
    fake_google_env: tuple[_FakeDb, os_mod.GoogleOAuthManager],
) -> None:
    _, mgr = fake_google_env
    res = mgr.create_authorization_url(services=["gmail", "calendar"])
    assert res["success"] is True
    assert "code_challenge=" in res["auth_url"]
    assert "code_challenge_method=S256" in res["auth_url"]
    state_id = res["state_id"]
    assert state_id.startswith("gws_")

    state_doc = mgr.lookup_pending_state(state_id)
    assert state_doc is not None
    assert state_doc["code_verifier"]

    # Second lookup with the same CSRF state must be rejected
    with pytest.raises(os_mod.GoogleAuthError) as exc_info:
        mgr.lookup_pending_state(state_id)
    assert exc_info.value.classified.category == ec.GoogleErrorCategory.MISSING_AUTH


@pytest.mark.asyncio
async def test_oauth_callback_encryption_sanitization_refresh_and_revoked(
    fake_google_env: tuple[_FakeDb, os_mod.GoogleOAuthManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, mgr = fake_google_env
    auth_info = mgr.create_authorization_url(services=["gmail", "drive"])
    state_doc = mgr.lookup_pending_state(auth_info["state_id"])
    assert state_doc is not None

    class _FakeResp:
        def __init__(self, status_code: int, body: dict[str, Any]) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self) -> dict[str, Any]:
            return self._body

    class _FakeAsyncClient:
        mode = "callback"

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, data: dict[str, Any] | None = None, **kwargs: Any) -> _FakeResp:
            if _FakeAsyncClient.mode == "callback":
                assert data and "code_verifier" in data
                return _FakeResp(
                    200,
                    {
                        "access_token": "ya29.secret-access-token",
                        "refresh_token": "1//secret-refresh-token",
                        "expires_in": 3600,
                        "scope": " ".join(auth_info["requested_scopes"]),
                    },
                )
            if _FakeAsyncClient.mode == "refresh_ok":
                return _FakeResp(
                    200,
                    {
                        "access_token": "ya29.refreshed-access-token",
                        "expires_in": 3600,
                    },
                )
            return _FakeResp(
                400,
                {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
            )

        async def get(self, url: str, headers: dict[str, str] | None = None) -> _FakeResp:
            return _FakeResp(
                200,
                {"email": "user@example.com", "name": "Test User", "sub": "sub-123"},
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    result = await mgr.complete_oauth_callback(code="auth-code-123", state_doc=state_doc)
    assert result["status"] == "connected"
    assert result["account"]["email"] == "user@example.com"

    # Raw stored document must encrypt tokens; sanitized status must never expose raw tokens
    raw_doc = db["google_integrations"].find_one({"integration_id": "default"})
    assert raw_doc is not None
    assert "ya29.secret-access-token" not in json.dumps(raw_doc, default=str)
    assert "1//secret-refresh-token" not in json.dumps(raw_doc, default=str)
    status_dump = json.dumps(result)
    assert "ya29." not in status_dump
    assert "1//" not in status_dump

    # Force expiry -> automatic single refresh succeeds
    db["google_integrations"].update_one(
        {"integration_id": "default"},
        {"$set": {"token_expires_at": time.time() - 300}},
    )
    _FakeAsyncClient.mode = "refresh_ok"
    tok, acct = await mgr.get_valid_access_token(service="gmail")
    assert tok == "ya29.refreshed-access-token"
    assert acct == "user@example.com"

    # Missing scope for unselected service -> INSUFFICIENT_SCOPES
    with pytest.raises(os_mod.GoogleAuthError) as scope_exc:
        await mgr.get_valid_access_token(service="sheets")
    assert scope_exc.value.classified.category == ec.GoogleErrorCategory.INSUFFICIENT_SCOPES
    assert scope_exc.value.classified.requires_reauth is True

    # Revoked refresh token -> marks NEEDS_REAUTH
    db["google_integrations"].update_one(
        {"integration_id": "default"},
        {"$set": {"token_expires_at": time.time() - 300}},
    )
    _FakeAsyncClient.mode = "revoked"
    with pytest.raises(os_mod.GoogleAuthError) as rev_exc:
        await mgr.refresh_access_token(service="gmail")
    assert rev_exc.value.classified.category == ec.GoogleErrorCategory.INVALID_REFRESH_TOKEN
    assert mgr.get_sanitized_status()["status"] == "needs_reauth"

    # Disconnect securely clears credentials
    disconnected = await mgr.disconnect()
    assert disconnected["status"] == "disconnected"
    raw_after = db["google_integrations"].find_one({"integration_id": "default"})
    assert raw_after is not None
    assert raw_after["access_token_enc"] == ""
    assert raw_after["refresh_token_enc"] == ""


@pytest.mark.asyncio
async def test_per_service_disable_and_mcp_discovery_and_people_readonly(
    fake_google_env: tuple[_FakeDb, os_mod.GoogleOAuthManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, mgr = fake_google_env
    # Seed connected multi-service record
    all_scopes = mgr.compute_scopes_for_services(["gmail", "drive", "people"])
    db["google_integrations"].insert_one(
        {
            "integration_id": "default",
            "status": "connected",
            "token_status": "valid",
            "account": {"email": "acct@example.com"},
            "granted_scopes": all_scopes,
            "enabled_services": {"gmail": True, "drive": False, "people": True},
            "access_token_enc": mgr._encrypt("ya29.valid"),
            "refresh_token_enc": mgr._encrypt("1//valid-refresh"),
            "token_expires_at": time.time() + 3600,
        }
    )

    client = wm_mod.GoogleWorkspaceMCPClient()

    # Disabled service must fail cleanly without network call
    drive_res = await client.execute_remote_tool(
        tool_id="root--google--drive--search_files",
        arguments={"query": "budget"},
    )
    assert drive_res["success"] is False
    assert "disabled" in drive_res["message"].lower()

    # Disallowed / hallucinated tool must be rejected by allowlist
    disallowed = await client.execute_remote_tool(
        tool_id="root--google--gmail--export_entire_mailbox",
        arguments={},
    )
    assert disallowed["success"] is False
    assert disallowed["error"] == "disallowed_google_tool"

    # People write attempt must be blocked (strictly read-only)
    people_write = await client.execute_remote_tool(
        tool_id="root--google--people--delete_contact",
        arguments={"resourceName": "people/c1"},
    )
    assert people_write["success"] is False

    # Dynamic tools/list discovery + Streamable HTTP SSE + pagination response
    async def _fake_post_jsonrpc(
        *,
        url: str,
        method: str,
        params: dict[str, Any] | None = None,
        access_token: str | None = None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        if method == "initialize":
            return 200, {"jsonrpc": "2.0", "id": "1", "result": {"protocolVersion": "2025-03-26"}}, {}
        if method == "tools/list":
            return (
                200,
                {
                    "jsonrpc": "2.0",
                    "id": "2",
                    "result": {
                        "tools": [
                            {
                                "name": "search_threads",
                                "description": "Search Gmail threads.",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"query": {"type": "string"}, "pageToken": {"type": "string"}},
                                },
                            },
                            {
                                "name": "internal_unsupported_admin_dump",
                                "description": "Should be filtered by allowlist",
                                "inputSchema": {"type": "object", "properties": {}},
                            },
                        ]
                    },
                },
                {},
            )
        if method == "tools/call":
            big_body = "Header: Important Invoice\n" + ("Line of content. " * 250) + "\nTotal Due: $412.00"
            return (
                200,
                {
                    "jsonrpc": "2.0",
                    "id": "3",
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "messages": [{"id": "m1", "snippet": big_body}],
                                        "nextPageToken": "page-token-2",
                                    }
                                ),
                            }
                        ]
                    },
                },
                {},
            )
        raise AssertionError(f"Unexpected method {method}")

    monkeypatch.setattr(client, "_post_jsonrpc", _fake_post_jsonrpc)
    discovered = await client.discover_service_tools("gmail", force_refresh=True)
    assert [t["remote_name"] for t in discovered] == ["search_threads"]

    read_res = await client.execute_remote_tool(
        tool_id="root--google--gmail--search_threads",
        arguments={"query": "invoice"},
    )
    assert read_res["success"] is True
    assert read_res["account"] == "acct@example.com"
    assert read_res["result"]["nextPageToken"] == "page-token-2"
    assert "$412.00" in read_res["result"]["messages"][0]["snippet"]


def test_google_error_classification_matrix() -> None:
    net_err = ec.classify_google_error(service="gmail", exception=httpx.ConnectTimeout("timeout"))
    assert net_err.category == ec.GoogleErrorCategory.NETWORK_ERROR
    assert net_err.requires_reauth is False

    rate_err = ec.classify_google_error(service="drive", http_status=429, payload={"error": {"message": "Rate limit exceeded"}})
    assert rate_err.category == ec.GoogleErrorCategory.RATE_LIMITED
    assert rate_err.retryable_read is True

    api_off = ec.classify_google_error(
        service="sheets",
        http_status=403,
        payload={"error": {"message": "Google Sheets API has not been used in project before or it is disabled."}},
    )
    assert api_off.category == ec.GoogleErrorCategory.API_NOT_ENABLED
    assert api_off.requires_reauth is False

    scope_err = ec.classify_google_error(
        service="calendar",
        http_status=403,
        payload={"error": {"message": "Request had insufficient authentication scopes."}},
        fallback_scopes=["https://www.googleapis.com/auth/calendar.events"],
    )
    assert scope_err.category == ec.GoogleErrorCategory.INSUFFICIENT_SCOPES
    assert scope_err.requires_reauth is True
    assert "https://www.googleapis.com/auth/calendar.events" in scope_err.missing_scopes

    admin_err = ec.classify_google_error(
        service="people",
        http_status=403,
        payload={"error": {"message": "Access blocked by your Workspace administrator policy (admin_policy_enforced)."}},
    )
    assert admin_err.category == ec.GoogleErrorCategory.ADMIN_RESTRICTED
