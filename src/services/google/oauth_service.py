from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from cryptography.fernet import Fernet, InvalidToken
import httpx

from src.core.configs import (
    BASKET_DB,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
    GOOGLE_REDIRECT_URI,
)
from src.services.db.db import get_db
from src.services.google.error_classifier import (
    GoogleClassifiedError,
    GoogleErrorCategory,
    classify_google_error,
)

logger = logging.getLogger(__name__)

DEFAULT_INTEGRATION_ID = "default"
BASE_IDENTITY_SCOPES = ("openid", "email", "profile")

GOOGLE_WORKSPACE_SERVICES: dict[str, dict[str, Any]] = {
    "gmail": {
        "label": "Gmail",
        "mcp_url": "https://gmailmcp.googleapis.com/mcp/v1",
        "self_mcp_url": "https://gmailmcp.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/gmail.modify",
        ],
        "read_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
        "write_scopes": [
            "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/gmail.modify",
        ],
        "description": "Search, read, draft, label, archive, reply, and send emails.",
    },
    "calendar": {
        "label": "Calendar",
        "mcp_url": "https://calendarmcp.googleapis.com/mcp/v1",
        "self_mcp_url": "https://calendarmcp.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
            "https://www.googleapis.com/auth/calendar.events.freebusy",
            "https://www.googleapis.com/auth/calendar.events.readonly",
            "https://www.googleapis.com/auth/calendar.events",
        ],
        "read_scopes": [
            "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
            "https://www.googleapis.com/auth/calendar.events.freebusy",
            "https://www.googleapis.com/auth/calendar.events.readonly",
        ],
        "write_scopes": ["https://www.googleapis.com/auth/calendar.events"],
        "description": "List calendars, view/search events, check free/busy availability, and manage events.",
    },
    "drive": {
        "label": "Drive",
        "mcp_url": "https://drivemcp.googleapis.com/mcp/v1",
        "self_mcp_url": "https://drivemcp.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
        ],
        "read_scopes": ["https://www.googleapis.com/auth/drive.readonly"],
        "write_scopes": ["https://www.googleapis.com/auth/drive.file"],
        "description": "Search, list, read, download, export, upload, copy, move, and trash files.",
    },
    "tasks": {
        "label": "Tasks",
        "mcp_url": "https://tasksmcp.googleapis.com/mcp/v1",
        "self_mcp_url": "https://tasksmcp.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/tasks.readonly",
            "https://www.googleapis.com/auth/tasks",
        ],
        "read_scopes": ["https://www.googleapis.com/auth/tasks.readonly"],
        "write_scopes": ["https://www.googleapis.com/auth/tasks"],
        "description": "List task lists/tasks and create, update, complete, or delete tasks.",
    },
    "docs": {
        "label": "Docs",
        "mcp_url": "https://docsmcp.googleapis.com/mcp/v1",
        "self_mcp_url": "https://docsmcp.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
            "https://www.googleapis.com/auth/documents.readonly",
            "https://www.googleapis.com/auth/documents",
        ],
        "read_scopes": ["https://www.googleapis.com/auth/documents.readonly"],
        "write_scopes": ["https://www.googleapis.com/auth/documents"],
        "description": "Read, create, edit, and export Google Docs.",
    },
    "sheets": {
        "label": "Sheets",
        "mcp_url": "https://sheetsmcp.googleapis.com/mcp/v1",
        "self_mcp_url": "https://sheetsmcp.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
            "https://www.googleapis.com/auth/spreadsheets.readonly",
            "https://www.googleapis.com/auth/spreadsheets",
        ],
        "read_scopes": ["https://www.googleapis.com/auth/spreadsheets.readonly"],
        "write_scopes": ["https://www.googleapis.com/auth/spreadsheets"],
        "description": "Read ranges/metadata, search, create, update cells/formulas, and export Sheets.",
    },
    "people": {
        "label": "People",
        "mcp_url": "https://people.googleapis.com/mcp/v1",
        "self_mcp_url": "https://people.googleapis.com/mcp/v1self",
        "scopes": [
            "https://www.googleapis.com/auth/userinfo.profile",
            "https://www.googleapis.com/auth/contacts.readonly",
        ],
        "read_scopes": [
            "https://www.googleapis.com/auth/userinfo.profile",
            "https://www.googleapis.com/auth/contacts.readonly",
        ],
        "optional_org_scopes": [
            "https://www.googleapis.com/auth/directory.readonly",
        ],
        "write_scopes": [],
        "description": "Read user profile, personal contacts, and organization directory (read-only).",
    },
}

DEFAULT_ENABLED_SERVICES = list(GOOGLE_WORKSPACE_SERVICES.keys())


class GoogleAuthError(RuntimeError):
    """Structured authorization error surfaced cleanly without leaking credentials."""

    def __init__(self, classified: GoogleClassifiedError) -> None:
        super().__init__(classified.message)
        self.classified = classified


def _get_or_create_fernet() -> Fernet:
    """Resolve symmetric Fernet cipher for encrypting OAuth tokens at rest."""
    env_key = os.getenv("GOOGLE_TOKEN_ENCRYPTION_KEY", "").strip()
    if env_key:
        try:
            return Fernet(env_key.encode("utf-8"))
        except Exception:
            derived = base64.urlsafe_b64encode(hashlib.sha256(env_key.encode("utf-8")).digest())
            return Fernet(derived)

    key_path = Path(__file__).resolve().parents[3] / "infrastructure" / ".oauth_fernet.key"
    try:
        if key_path.exists():
            raw = key_path.read_bytes().strip()
            return Fernet(raw)
        key_path.parent.mkdir(parents=True, exist_ok=True)
        generated = Fernet.generate_key()
        key_path.write_bytes(generated)
        return Fernet(generated)
    except Exception:
        # Ephemeral deterministic fallback derived from client secret if filesystem key fails
        seed = (GOOGLE_CLIENT_SECRET or "basket_local_oauth_fallback").encode("utf-8")
        derived = base64.urlsafe_b64encode(hashlib.sha256(seed).digest())
        return Fernet(derived)


def _pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _scope_equivalent(granted: set[str], required: str) -> bool:
    """Check whether granted OAuth scopes satisfy `required` (including broader write scopes)."""
    if required in granted:
        return True
    # Google treats full scopes as supersets of readonly equivalents
    broad_satisfies = {
        "https://www.googleapis.com/auth/gmail.readonly": {
            "https://www.googleapis.com/auth/gmail.modify",
            "https://mail.google.com/",
        },
        "https://www.googleapis.com/auth/gmail.compose": {
            "https://www.googleapis.com/auth/gmail.modify",
            "https://mail.google.com/",
        },
        "https://www.googleapis.com/auth/calendar.events.readonly": {
            "https://www.googleapis.com/auth/calendar.events",
            "https://www.googleapis.com/auth/calendar",
        },
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly": {
            "https://www.googleapis.com/auth/calendar.readonly",
            "https://www.googleapis.com/auth/calendar",
        },
        "https://www.googleapis.com/auth/drive.readonly": {
            "https://www.googleapis.com/auth/drive",
        },
        "https://www.googleapis.com/auth/tasks.readonly": {
            "https://www.googleapis.com/auth/tasks",
        },
        "https://www.googleapis.com/auth/documents.readonly": {
            "https://www.googleapis.com/auth/documents",
        },
        "https://www.googleapis.com/auth/spreadsheets.readonly": {
            "https://www.googleapis.com/auth/spreadsheets",
        },
        "https://www.googleapis.com/auth/userinfo.profile": {
            "profile",
        },
        "email": {"https://www.googleapis.com/auth/userinfo.email"},
        "profile": {"https://www.googleapis.com/auth/userinfo.profile"},
    }
    for sup in broad_satisfies.get(required, set()):
        if sup in granted:
            return True
    return False


class GoogleOAuthManager:
    """
    Central OAuth 2.0 + PKCE manager for Google Workspace across Basket and Quince.
    Refresh tokens and access tokens are encrypted at rest and never exposed to client UIs.
    """

    def __init__(self, fernet: Fernet | None = None) -> None:
        self._fernet = fernet or _get_or_create_fernet()
        self._ensure_indexes()

    def _ensure_indexes(self) -> None:
        try:
            db = get_db(BASKET_DB)
            db["google_oauth_states"].create_index("created_at", expireAfterSeconds=600)
            db["google_oauth_states"].create_index("state_id", unique=True)
            db["google_integrations"].create_index("integration_id", unique=True)
        except Exception as exc:
            logger.debug("Skipping Google OAuth index setup: %s", exc)

    def _encrypt(self, plaintext: str | None) -> str:
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def _decrypt(self, ciphertext: str | None) -> str:
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except (InvalidToken, Exception):
            return ""

    def compute_scopes_for_services(
        self,
        services: list[str] | None = None,
        *,
        include_org_directory: bool = False,
    ) -> list[str]:
        selected = [s for s in (services or DEFAULT_ENABLED_SERVICES) if s in GOOGLE_WORKSPACE_SERVICES]
        if not selected:
            selected = list(DEFAULT_ENABLED_SERVICES)

        scopes: list[str] = list(BASE_IDENTITY_SCOPES)
        seen = set(scopes)
        for svc in selected:
            spec = GOOGLE_WORKSPACE_SERVICES[svc]
            for sc in spec.get("scopes", []):
                if sc not in seen:
                    seen.add(sc)
                    scopes.append(sc)
            if include_org_directory:
                for sc in spec.get("optional_org_scopes", []):
                    if sc not in seen:
                        seen.add(sc)
                        scopes.append(sc)
        return scopes

    def create_authorization_url(
        self,
        *,
        fruit: str = "quince",
        services: list[str] | None = None,
        include_org_directory: bool = False,
        login_hint: str | None = None,
        action: str = "connect",
    ) -> dict[str, Any]:
        if not GOOGLE_CLIENT_ID:
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.API_NOT_ENABLED,
                    message="GOOGLE_CLIENT_ID is not configured in Basket environment.",
                )
            )

        requested_services = [
            s for s in (services or DEFAULT_ENABLED_SERVICES) if s in GOOGLE_WORKSPACE_SERVICES
        ] or list(DEFAULT_ENABLED_SERVICES)

        # Merge with already-enabled scopes if reauthorizing incrementally
        existing = self._load_connection_doc()
        existing_scopes = set(existing.get("granted_scopes") or []) if existing else set()
        new_scopes = self.compute_scopes_for_services(
            requested_services,
            include_org_directory=include_org_directory,
        )
        merged_scopes = list(dict.fromkeys([*new_scopes, *sorted(existing_scopes)]))

        state_id = f"gws_{secrets.token_urlsafe(24)}"
        verifier, challenge = _pkce_pair()

        db = get_db(BASKET_DB)
        db["google_oauth_states"].insert_one({
            "state_id": state_id,
            "code_verifier": self._encrypt(verifier),
            "fruit": fruit,
            "action": action,
            "requested_services": requested_services,
            "requested_scopes": merged_scopes,
            "include_org_directory": bool(include_org_directory),
            "created_at": datetime.now(timezone.utc),
        })

        params: dict[str, str] = {
            "client_id": GOOGLE_CLIENT_ID,
            "redirect_uri": GOOGLE_REDIRECT_URI,
            "response_type": "code",
            "scope": " ".join(merged_scopes),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state_id,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        effective_hint = login_hint or ((existing or {}).get("account") or {}).get("email")
        if effective_hint:
            params["login_hint"] = str(effective_hint)

        return {
            "success": True,
            "auth_url": f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}",
            "state_id": state_id,
            "requested_services": requested_services,
            "requested_scopes": merged_scopes,
            "redirect_uri": GOOGLE_REDIRECT_URI,
        }

    def lookup_pending_state(self, state_id: str) -> dict[str, Any] | None:
        if not state_id or not state_id.startswith("gws_"):
            return None
        db = get_db(BASKET_DB)
        doc = db["google_oauth_states"].find_one_and_delete({"state_id": state_id})
        if doc is None:
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.MISSING_AUTH,
                    message="OAuth state missing, expired, or already used (CSRF validation failed).",
                    requires_reauth=True,
                )
            )
        doc["code_verifier"] = self._decrypt(doc.get("code_verifier"))
        return doc

    async def complete_oauth_callback(
        self,
        *,
        code: str,
        state_doc: dict[str, Any],
    ) -> dict[str, Any]:
        if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.API_NOT_ENABLED,
                    message="GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET not configured.",
                )
            )

        payload: dict[str, str] = {
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": GOOGLE_REDIRECT_URI,
            "grant_type": "authorization_code",
        }
        verifier = str(state_doc.get("code_verifier") or "")
        if verifier:
            payload["code_verifier"] = verifier

        async with httpx.AsyncClient(timeout=20.0) as client:
            token_resp = await client.post("https://oauth2.googleapis.com/token", data=payload)
            if token_resp.status_code != 200:
                err_data = _safe_json(token_resp)
                raise GoogleAuthError(
                    classify_google_error(http_status=token_resp.status_code, payload=err_data)
                )
            token_data = token_resp.json()
            access_token = str(token_data.get("access_token") or "")
            if not access_token:
                raise GoogleAuthError(
                    GoogleClassifiedError(
                        category=GoogleErrorCategory.MISSING_AUTH,
                        message="Google did not return an access token.",
                        requires_reauth=True,
                    )
                )

            userinfo_resp = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            user_info = userinfo_resp.json() if userinfo_resp.status_code == 200 else {}

        existing = self._load_connection_doc() or {}
        refresh_token = str(token_data.get("refresh_token") or "") or self._decrypt(existing.get("refresh_token_enc"))
        scope_str = str(token_data.get("scope") or "")
        granted_scopes = [s for s in scope_str.split() if s] if scope_str else list(state_doc.get("requested_scopes") or [])
        expires_in = int(token_data.get("expires_in") or 3600)
        now = time.time()

        prev_enabled = existing.get("enabled_services") or {}
        enabled_services = {
            svc: bool(prev_enabled.get(svc, True))
            for svc in GOOGLE_WORKSPACE_SERVICES
        }

        doc = {
            "integration_id": DEFAULT_INTEGRATION_ID,
            "status": "connected",
            "token_status": "valid",
            "account": {
                "email": str(user_info.get("email") or ""),
                "name": str(user_info.get("name") or ""),
                "picture": str(user_info.get("picture") or ""),
                "sub": str(user_info.get("id") or ""),
            },
            "access_token_enc": self._encrypt(access_token),
            "refresh_token_enc": self._encrypt(refresh_token),
            "token_expires_at": now + expires_in,
            "granted_scopes": granted_scopes,
            "enabled_services": enabled_services,
            "include_org_directory": bool(
                state_doc.get("include_org_directory")
                or "https://www.googleapis.com/auth/directory.readonly" in granted_scopes
            ),
            "last_auth_at": datetime.now(timezone.utc).isoformat(),
            "last_error": "",
            "updated_at": now,
        }
        db = get_db(BASKET_DB)
        db["google_integrations"].update_one(
            {"integration_id": DEFAULT_INTEGRATION_ID},
            {"$set": doc},
            upsert=True,
        )
        return self.get_sanitized_status()

    def _load_connection_doc(self) -> dict[str, Any] | None:
        try:
            db = get_db(BASKET_DB)
            return db["google_integrations"].find_one({"integration_id": DEFAULT_INTEGRATION_ID})
        except Exception as exc:
            logger.debug("Unable to read google_integrations: %s", exc)
            return None

    def set_service_enabled(self, service: str, enabled: bool) -> dict[str, Any]:
        if service not in GOOGLE_WORKSPACE_SERVICES:
            raise ValueError(f"Unknown Google Workspace service '{service}'.")
        db = get_db(BASKET_DB)
        existing = self._load_connection_doc() or {
            "integration_id": DEFAULT_INTEGRATION_ID,
            "status": "disconnected",
            "token_status": "missing",
            "account": {},
            "granted_scopes": [],
            "enabled_services": {k: True for k in GOOGLE_WORKSPACE_SERVICES},
        }
        enabled_map = dict(existing.get("enabled_services") or {k: True for k in GOOGLE_WORKSPACE_SERVICES})
        enabled_map[service] = bool(enabled)
        db["google_integrations"].update_one(
            {"integration_id": DEFAULT_INTEGRATION_ID},
            {"$set": {"enabled_services": enabled_map, "updated_at": time.time()}},
            upsert=True,
        )
        return self.get_sanitized_status()

    def mark_connection_issue(
        self,
        *,
        status: str | None = None,
        token_status: str | None = None,
        error_message: str = "",
    ) -> None:
        update_fields: dict[str, Any] = {"updated_at": time.time()}
        if status is not None:
            update_fields["status"] = status
        if token_status is not None:
            update_fields["token_status"] = token_status
        if error_message:
            update_fields["last_error"] = error_message
        try:
            db = get_db(BASKET_DB)
            db["google_integrations"].update_one(
                {"integration_id": DEFAULT_INTEGRATION_ID},
                {"$set": update_fields},
            )
        except Exception as exc:
            logger.warning("Failed updating Google integration status: %s", exc)

    async def get_valid_access_token(
        self,
        *,
        service: str,
        required_scopes: list[str] | None = None,
    ) -> tuple[str, str]:
        """
        Return `(access_token, account_email)` for an enabled & authorized service.
        Performs one secure refresh if expired. Never blames auth on network failures.
        """
        doc = self._load_connection_doc()
        if not doc or doc.get("status") == "disconnected":
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.MISSING_AUTH,
                    service=service,
                    message=(
                        f"Google Workspace is not connected for {service}. "
                        "Open Quince Settings and click Connect under Google Workspace."
                    ),
                    requires_reauth=True,
                )
            )

        enabled_map = doc.get("enabled_services") or {}
        if service in GOOGLE_WORKSPACE_SERVICES and not enabled_map.get(service, True):
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.PERMISSION_DENIED,
                    service=service,
                    message=(
                        f"Google {GOOGLE_WORKSPACE_SERVICES[service]['label']} is currently disabled in Quince Settings."
                    ),
                    requires_reauth=False,
                )
            )

        if doc.get("status") == "needs_reauth" or doc.get("token_status") == "revoked":
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.INVALID_REFRESH_TOKEN,
                    service=service,
                    message=(
                        f"Google Workspace authorization for {service} needs reauthorization. "
                        "Open Quince Settings and click Reauthorize."
                    ),
                    requires_reauth=True,
                )
            )

        granted = set(doc.get("granted_scopes") or [])
        needed = list(required_scopes or (GOOGLE_WORKSPACE_SERVICES.get(service, {}).get("scopes") or []))
        missing = [sc for sc in needed if not _scope_equivalent(granted, sc)]
        if missing:
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.INSUFFICIENT_SCOPES,
                    service=service,
                    message=(
                        f"Google {service} needs additional permissions ({len(missing)} missing scope(s)). "
                        "Open Quince Settings and click Reauthorize."
                    ),
                    requires_reauth=True,
                    missing_scopes=missing,
                )
            )

        access_token = self._decrypt(doc.get("access_token_enc"))
        refresh_token = self._decrypt(doc.get("refresh_token_enc"))
        expires_at = float(doc.get("token_expires_at") or 0)
        account_email = str((doc.get("account") or {}).get("email") or "")

        if access_token and expires_at > time.time() + 60.0:
            return access_token, account_email

        # Token expired or missing — attempt ONE secure refresh
        if not refresh_token:
            self.mark_connection_issue(
                status="needs_reauth",
                token_status="missing_refresh",
                error_message="Missing refresh token; reauthorization required.",
            )
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.INVALID_REFRESH_TOKEN,
                    service=service,
                    message="Google authorization expired and no refresh token is stored. Open Quince Settings and click Reauthorize.",
                    requires_reauth=True,
                )
            )

        return await self.refresh_access_token(service=service)

    async def refresh_access_token(self, *, service: str = "") -> tuple[str, str]:
        doc = self._load_connection_doc() or {}
        refresh_token = self._decrypt(doc.get("refresh_token_enc"))
        account_email = str((doc.get("account") or {}).get("email") or "")
        if not refresh_token or not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
            self.mark_connection_issue(
                status="needs_reauth",
                token_status="revoked",
                error_message="Refresh token unavailable or OAuth client unconfigured.",
            )
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.INVALID_REFRESH_TOKEN,
                    service=service,
                    message="Google refresh token unavailable. Open Quince Settings and click Reauthorize.",
                    requires_reauth=True,
                )
            )

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "client_id": GOOGLE_CLIENT_ID,
                        "client_secret": GOOGLE_CLIENT_SECRET,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    },
                )
        except Exception as exc:
            # CRITICAL: Never mark refresh token invalid or trigger reauth on a network failure
            raise GoogleAuthError(classify_google_error(service=service, exception=exc)) from exc

        if resp.status_code != 200:
            err_data = _safe_json(resp)
            classified = classify_google_error(
                service=service,
                http_status=resp.status_code,
                payload=err_data,
            )
            if classified.category in (
                GoogleErrorCategory.INVALID_REFRESH_TOKEN,
                GoogleErrorCategory.EXPIRED_TOKEN,
            ):
                self.mark_connection_issue(
                    status="needs_reauth",
                    token_status="revoked",
                    error_message=classified.message,
                )
            raise GoogleAuthError(classified)

        token_data = resp.json()
        new_access = str(token_data.get("access_token") or "")
        if not new_access:
            raise GoogleAuthError(
                GoogleClassifiedError(
                    category=GoogleErrorCategory.EXPIRED_TOKEN,
                    service=service,
                    message="Google token refresh returned no access_token.",
                    requires_reauth=True,
                )
            )

        expires_in = int(token_data.get("expires_in") or 3600)
        new_expires_at = time.time() + expires_in
        update_doc: dict[str, Any] = {
            "status": "connected",
            "token_status": "valid",
            "access_token_enc": self._encrypt(new_access),
            "token_expires_at": new_expires_at,
            "last_error": "",
            "updated_at": time.time(),
        }
        if token_data.get("scope"):
            update_doc["granted_scopes"] = [s for s in str(token_data["scope"]).split() if s]

        db = get_db(BASKET_DB)
        db["google_integrations"].update_one(
            {"integration_id": DEFAULT_INTEGRATION_ID},
            {"$set": update_doc},
        )
        return new_access, account_email

    async def disconnect(self) -> dict[str, Any]:
        doc = self._load_connection_doc()
        token_to_revoke = ""
        if doc:
            token_to_revoke = self._decrypt(doc.get("refresh_token_enc")) or self._decrypt(doc.get("access_token_enc"))

        if token_to_revoke:
            try:
                async with httpx.AsyncClient(timeout=8.0) as client:
                    await client.post(
                        "https://oauth2.googleapis.com/revoke",
                        data={"token": token_to_revoke},
                    )
            except Exception as exc:
                logger.warning("Best-effort Google token revocation failed cleanly: %s", exc)

        db = get_db(BASKET_DB)
        db["google_integrations"].update_one(
            {"integration_id": DEFAULT_INTEGRATION_ID},
            {
                "$set": {
                    "status": "disconnected",
                    "token_status": "missing",
                    "account": {},
                    "access_token_enc": "",
                    "refresh_token_enc": "",
                    "token_expires_at": 0,
                    "granted_scopes": [],
                    "last_error": "",
                    "updated_at": time.time(),
                }
            },
            upsert=True,
        )
        return self.get_sanitized_status()

    def get_sanitized_status(self) -> dict[str, Any]:
        """
        Return safe status metadata for Settings UI without ever returning OAuth tokens or secrets.
        """
        doc = self._load_connection_doc()
        oauth_configured = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
        if not doc:
            services_view = [
                {
                    "id": svc,
                    "label": spec["label"],
                    "description": spec["description"],
                    "enabled": True,
                    "status": "not_connected",
                    "missing_scopes": list(spec["scopes"]),
                }
                for svc, spec in GOOGLE_WORKSPACE_SERVICES.items()
            ]
            return {
                "oauth_configured": oauth_configured,
                "status": "disconnected",
                "token_status": "missing",
                "needs_reauth": False,
                "account": None,
                "granted_scopes": [],
                "last_auth_at": None,
                "last_error": "",
                "services": services_view,
            }

        status = str(doc.get("status") or "disconnected")
        token_status = str(doc.get("token_status") or "missing")
        expires_at = float(doc.get("token_expires_at") or 0)
        if status == "connected" and expires_at and expires_at <= time.time():
            token_status = "expired"

        granted = set(doc.get("granted_scopes") or [])
        enabled_map = doc.get("enabled_services") or {}
        needs_reauth = status == "needs_reauth" or token_status == "revoked"

        services_view = []
        for svc, spec in GOOGLE_WORKSPACE_SERVICES.items():
            enabled = bool(enabled_map.get(svc, True))
            missing = [sc for sc in spec["scopes"] if not _scope_equivalent(granted, sc)]
            if not enabled:
                svc_status = "disabled"
            elif status == "disconnected":
                svc_status = "not_connected"
            elif needs_reauth or missing:
                svc_status = "needs_authorization"
            else:
                svc_status = "connected"
            services_view.append({
                "id": svc,
                "label": spec["label"],
                "description": spec["description"],
                "enabled": enabled,
                "status": svc_status,
                "missing_scopes": missing,
            })

        return {
            "oauth_configured": oauth_configured,
            "status": status,
            "token_status": token_status,
            "needs_reauth": needs_reauth or any(s["status"] == "needs_authorization" for s in services_view),
            "account": doc.get("account") or None,
            "granted_scopes": sorted(granted),
            "last_auth_at": doc.get("last_auth_at"),
            "last_error": str(doc.get("last_error") or ""),
            "services": services_view,
        }


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        val = resp.json()
        return val if isinstance(val, dict) else {"raw": val}
    except Exception:
        return {"raw": resp.text}


_oauth_manager: GoogleOAuthManager | None = None


def get_google_oauth_manager() -> GoogleOAuthManager:
    global _oauth_manager
    if _oauth_manager is None:
        _oauth_manager = GoogleOAuthManager()
    return _oauth_manager
