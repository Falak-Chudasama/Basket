from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from src.services.google.oauth_service import (
    GOOGLE_WORKSPACE_SERVICES,
    GoogleAuthError,
    get_google_oauth_manager,
)
from src.services.google.workspace_mcp import get_google_workspace_mcp

integrations_router = APIRouter(prefix="/integrations", tags=["Integrations"])


class GoogleAuthorizeRequest(BaseModel):
    fruit: str = Field(default="quince")
    services: list[str] = Field(default_factory=lambda: list(GOOGLE_WORKSPACE_SERVICES.keys()))
    include_org_directory: bool = False
    login_hint: str | None = None
    action: str = "connect"


class GoogleServiceToggleRequest(BaseModel):
    service: str
    enabled: bool


@integrations_router.get("/google/status")
async def google_status_endpoint() -> dict[str, Any]:
    """Return sanitized Google Workspace authorization and per-service status."""
    return get_google_oauth_manager().get_sanitized_status()


@integrations_router.post("/google/authorize")
@integrations_router.post("/google/reauthorize")
async def google_authorize_endpoint(req: GoogleAuthorizeRequest | None = None) -> dict[str, Any]:
    """Generate PKCE + CSRF state Google OAuth authorization URL."""
    payload = req or GoogleAuthorizeRequest()
    try:
        return get_google_oauth_manager().create_authorization_url(
            fruit=payload.fruit,
            services=payload.services,
            include_org_directory=payload.include_org_directory,
            login_hint=payload.login_hint,
            action=payload.action,
        )
    except GoogleAuthError as exc:
        raise HTTPException(status_code=400, detail=exc.classified.message) from exc


@integrations_router.post("/google/disconnect")
async def google_disconnect_endpoint() -> dict[str, Any]:
    """Revoke tokens best-effort and clear central Google Workspace credentials."""
    return await get_google_oauth_manager().disconnect()


@integrations_router.post("/google/services")
async def google_toggle_service_endpoint(req: GoogleServiceToggleRequest) -> dict[str, Any]:
    """Enable or disable an individual Google Workspace service centrally."""
    try:
        return get_google_oauth_manager().set_service_enabled(req.service, req.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@integrations_router.get("/google/tools")
async def google_discover_tools_endpoint(service: str | None = None) -> dict[str, Any]:
    """List dynamically discovered allowlisted tools from official Google MCP endpoints."""
    mcp_client = get_google_workspace_mcp()
    targets = [service] if service else list(GOOGLE_WORKSPACE_SERVICES.keys())
    discovered: dict[str, Any] = {}
    for svc in targets:
        if svc not in GOOGLE_WORKSPACE_SERVICES:
            raise HTTPException(status_code=400, detail=f"Unknown service '{svc}'.")
        try:
            tools = await mcp_client.discover_service_tools(svc)
            discovered[svc] = tools
        except GoogleAuthError as exc:
            discovered[svc] = {"error": exc.classified.to_tool_error()}
    return {"services": discovered}
