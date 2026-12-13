"""
Tiered Reasoning & Model Allocation for Basket (Planner / Executor / Verifier).

Maintains strict local-first execution and privacy boundaries:
- Never sends private local file paths or browser/credential contents to cloud
  providers unless the user explicitly enabled cloud mode.
- Allows complexity-based escalation (planner/verifier -> stronger model) ONLY
  when explicitly configured and degrades gracefully back to local inference.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from src.core.configs import (
    AGENT_MAX_TOKENS,
    ALLOW_CLOUD_ESCALATION,
    EXECUTOR_MODEL_ID,
    GEMINI_API_KEYS,
    GEMINI_MODEL_NAME,
    LOCAL_VISION_ENABLED,
    PLANNER_MODEL_ID,
    PLANNER_THINKING_ENABLED,
    VERIFIER_MODEL_ID,
)

_PRIVATE_CONTENT_RE = re.compile(
    r"(?i)(?:file:///|[A-Z]:\\|/Users/|C:\\Users\\|password|passcode|otp|cvv|secret|bearer\s+|cookie|session_id|my\s+bill|bank|invoice)"
)


@dataclass(frozen=True)
class RoleAllocation:
    role: str  # "planner" | "executor" | "verifier"
    cloud: bool
    model: str | None
    thinking: bool
    temperature: float | None
    max_tokens: int
    vision_enabled: bool


def contains_private_context(text_or_messages: Any) -> bool:
    """Detect whether messages/query reference private local files, credentials, or sensitive pages."""
    if isinstance(text_or_messages, str):
        return bool(_PRIVATE_CONTENT_RE.search(text_or_messages))
    if isinstance(text_or_messages, list):
        for m in text_or_messages:
            c = getattr(m, "content", None) if not isinstance(m, dict) else m.get("content")
            if isinstance(c, str) and _PRIVATE_CONTENT_RE.search(c):
                return True
    return False


def is_vision_enabled_for_backend(
    *,
    cloud: bool,
    config_local_vision: bool | None = None,
) -> bool:
    if cloud:
        return True
    if config_local_vision is not None:
        return bool(config_local_vision)
    return bool(LOCAL_VISION_ENABLED)


def resolve_role_allocation(
    role: str,
    *,
    config: Any,
    complexity: str = "simple",
    messages: list[Any] | None = None,
    has_screenshots: bool = False,
) -> RoleAllocation:
    """
    Allocate model tier, backend (local vs explicit opt-in cloud), thinking, and token budget
    for a given reasoning role ('planner', 'executor', 'verifier').
    """
    role_norm = role.lower().strip()
    user_cloud = bool(getattr(config, "cloud", False))
    allow_escalation = bool(getattr(config, "allow_cloud_escalation", ALLOW_CLOUD_ESCALATION))
    cloud_keys_ready = bool(GEMINI_API_KEYS)

    # Privacy boundary: if user did NOT explicitly toggle cloud mode, never escalate
    # requests that contain private local file paths, credentials, or sensitive browser state.
    is_private = has_screenshots or contains_private_context(messages or [])

    use_cloud = False
    if user_cloud and cloud_keys_ready:
        use_cloud = True
    elif (
        allow_escalation
        and cloud_keys_ready
        and not is_private
        and role_norm in ("planner", "verifier")
        and complexity == "complex"
    ):
        use_cloud = True

    cfg_local_vision = getattr(config, "local_vision", None)
    vision_enabled = is_vision_enabled_for_backend(
        cloud=use_cloud,
        config_local_vision=cfg_local_vision,
    )

    base_model = getattr(config, "model", None)
    if role_norm == "planner":
        chosen_model = (GEMINI_MODEL_NAME if use_cloud else (PLANNER_MODEL_ID or base_model))
        cfg_think = getattr(config, "planner_thinking", None)
        thinking = bool(PLANNER_THINKING_ENABLED if cfg_think is None else cfg_think) and complexity != "simple"
        return RoleAllocation(
            role="planner",
            cloud=use_cloud,
            model=chosen_model,
            thinking=thinking,
            temperature=0.2,
            max_tokens=1024,
            vision_enabled=vision_enabled,
        )

    if role_norm == "verifier":
        chosen_model = (GEMINI_MODEL_NAME if use_cloud else (VERIFIER_MODEL_ID or base_model))
        return RoleAllocation(
            role="verifier",
            cloud=use_cloud,
            model=chosen_model,
            thinking=False,
            temperature=0.0,
            max_tokens=768,
            vision_enabled=vision_enabled,
        )

    # Default: "executor"
    chosen_model = (GEMINI_MODEL_NAME if use_cloud else (EXECUTOR_MODEL_ID or base_model))
    return RoleAllocation(
        role="executor",
        cloud=use_cloud,
        model=chosen_model,
        thinking=bool(getattr(config, "executor_thinking", False)),
        temperature=0.0,
        max_tokens=max(AGENT_MAX_TOKENS, 1024) if use_cloud else AGENT_MAX_TOKENS,
        vision_enabled=vision_enabled,
    )
