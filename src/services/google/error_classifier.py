from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
from typing import Any


class GoogleErrorCategory(str, Enum):
    MISSING_AUTH = "missing_auth"
    EXPIRED_TOKEN = "expired_token"
    INVALID_REFRESH_TOKEN = "invalid_refresh_token"
    INSUFFICIENT_SCOPES = "insufficient_scopes"
    API_NOT_ENABLED = "api_not_enabled"
    PERMISSION_DENIED = "permission_denied"
    ADMIN_RESTRICTED = "admin_restricted"
    RATE_LIMITED = "rate_limited"
    NETWORK_ERROR = "network_error"
    TRANSIENT_SERVER_ERROR = "transient_server_error"
    BAD_REQUEST = "bad_request"


@dataclass(slots=True)
class GoogleClassifiedError:
    category: GoogleErrorCategory
    message: str
    service: str = ""
    requires_reauth: bool = False
    retryable_read: bool = False
    retryable_mutation: bool = False
    missing_scopes: list[str] = field(default_factory=list)
    http_status: int | None = None

    def to_tool_error(self) -> dict[str, Any]:
        return {
            "success": False,
            "error": self.category.value,
            "message": self.message,
            "service": self.service,
            "requires_reauth": self.requires_reauth,
            "missing_scopes": list(self.missing_scopes),
            "http_status": self.http_status,
            "recoverable": self.retryable_read,
            "terminate": False,
        }


_SCOPE_URL_RE = re.compile(r"https://www\.googleapis\.com/auth/[A-Za-z0-9._-]+")


def classify_google_error(
    *,
    service: str = "",
    http_status: int | None = None,
    payload: Any = None,
    exception: BaseException | None = None,
    fallback_scopes: list[str] | None = None,
) -> GoogleClassifiedError:
    """
    Deterministically classify Google OAuth / Workspace MCP failures without conflating
    network/transient outages with broken authorization.
    """
    if exception is not None:
        exc_name = type(exception).__name__.lower()
        exc_msg = str(exception).strip()
        if any(tok in exc_name for tok in ("connect", "timeout", "network", "remoteprotocol", "readerror", "dns")):
            return GoogleClassifiedError(
                category=GoogleErrorCategory.NETWORK_ERROR,
                message=f"Network error contacting Google {service or 'Workspace'}: {exc_msg or exc_name}",
                service=service,
                requires_reauth=False,
                retryable_read=True,
                retryable_mutation=False,
                http_status=http_status,
            )

    raw_text = ""
    error_code = ""
    if isinstance(payload, dict):
        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            error_code = str(err_obj.get("status") or err_obj.get("code") or "")
            raw_text = str(err_obj.get("message") or payload)
        else:
            error_code = str(err_obj or payload.get("code") or "")
            raw_text = str(payload.get("error_description") or payload.get("message") or payload)
    elif payload is not None:
        raw_text = str(payload)
    elif exception is not None:
        raw_text = str(exception)

    low = f"{error_code} {raw_text}".lower()

    # Never mark network errors as reauth
    if any(tok in low for tok in ("connection refused", "timed out", "name or service not known", "getaddrinfo", "ssl", "connection reset")):
        return GoogleClassifiedError(
            category=GoogleErrorCategory.NETWORK_ERROR,
            message=f"Temporary network failure reaching Google {service or 'Workspace'}. Retry shortly.",
            service=service,
            requires_reauth=False,
            retryable_read=True,
            retryable_mutation=False,
            http_status=http_status,
        )

    if http_status == 429 or "rate limit" in low or "ratelimitexceeded" in low or "quota exceeded" in low or "resource_exhausted" in low:
        return GoogleClassifiedError(
            category=GoogleErrorCategory.RATE_LIMITED,
            message=f"Google {service or 'Workspace'} rate limit hit. Backing off briefly.",
            service=service,
            requires_reauth=False,
            retryable_read=True,
            retryable_mutation=False,
            http_status=http_status or 429,
        )

    if (http_status is not None and http_status >= 500) or "unavailable" in low or "backend error" in low:
        return GoogleClassifiedError(
            category=GoogleErrorCategory.TRANSIENT_SERVER_ERROR,
            message=f"Google {service or 'Workspace'} service temporarily unavailable (HTTP {http_status or 503}).",
            service=service,
            requires_reauth=False,
            retryable_read=True,
            retryable_mutation=False,
            http_status=http_status,
        )

    # Insufficient OAuth scopes
    if (
        "insufficient" in low
        or "access_token_scope_insufficient" in low
        or "insufficientpermissions" in low
        or "missing required scope" in low
    ):
        found_scopes = _SCOPE_URL_RE.findall(raw_text) or list(fallback_scopes or [])
        return GoogleClassifiedError(
            category=GoogleErrorCategory.INSUFFICIENT_SCOPES,
            message=(
                f"Google {service or 'Workspace'} requires additional OAuth permissions. "
                "Open Quince Settings and click Reauthorize under Google Workspace."
            ),
            service=service,
            requires_reauth=True,
            missing_scopes=found_scopes,
            http_status=http_status or 403,
        )

    # API not enabled in Google Cloud Console
    if (
        "has not been used in project" in low
        or "it is disabled" in low
        or "service_disabled" in low
        or "accessnotconfigured" in low
        or "api has not been enabled" in low
    ):
        return GoogleClassifiedError(
            category=GoogleErrorCategory.API_NOT_ENABLED,
            message=(
                f"Google API for {service or 'Workspace'} is not enabled in the configured Google Cloud project. "
                "Enable it in Google Cloud Console."
            ),
            service=service,
            requires_reauth=False,
            http_status=http_status or 403,
        )

    # Admin policy restrictions (Google Workspace organization blocks)
    if (
        "admin_policy_enforced" in low
        or "blocked by your administrator" in low
        or "organization policy" in low
        or "domain_policy" in low
        or "access_denied" in low and "admin" in low
    ):
        return GoogleClassifiedError(
            category=GoogleErrorCategory.ADMIN_RESTRICTED,
            message=f"Access to Google {service or 'Workspace'} is restricted by your Workspace administrator.",
            service=service,
            requires_reauth=False,
            http_status=http_status or 403,
        )

    # Invalid / revoked refresh token
    if "invalid_grant" in low or "token has been expired or revoked" in low or "revoked" in low:
        return GoogleClassifiedError(
            category=GoogleErrorCategory.INVALID_REFRESH_TOKEN,
            message=(
                f"Google authorization for {service or 'Workspace'} has expired or been revoked. "
                "Open Quince Settings and click Reauthorize."
            ),
            service=service,
            requires_reauth=True,
            http_status=http_status or 401,
        )

    # Expired / invalid access token (before/after refresh attempt)
    if http_status == 401 or "unauthenticated" in low or "invalid_token" in low or "invalid credentials" in low:
        return GoogleClassifiedError(
            category=GoogleErrorCategory.EXPIRED_TOKEN,
            message=f"Google access token expired for {service or 'Workspace'}.",
            service=service,
            requires_reauth=True,
            retryable_read=True,
            http_status=401,
        )

    if http_status == 403 or "permission_denied" in low or "forbidden" in low:
        return GoogleClassifiedError(
            category=GoogleErrorCategory.PERMISSION_DENIED,
            message=f"Google account does not have permission for this {service or 'Workspace'} resource.",
            service=service,
            requires_reauth=False,
            http_status=403,
        )

    return GoogleClassifiedError(
        category=GoogleErrorCategory.BAD_REQUEST,
        message=raw_text or f"Google {service or 'Workspace'} request failed (HTTP {http_status}).",
        service=service,
        requires_reauth=False,
        http_status=http_status,
    )
