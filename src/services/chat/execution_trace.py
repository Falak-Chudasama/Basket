"""
Unified Execution Tracing across Basket orchestration and Quince RTSI.

Tracks task_id, trace_id, model calls, selected tools, action outcomes,
observation sizes, compactions, retries, state transitions, verification,
execution timing, and failures with strict secret redaction.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

from src.services.chat.observation_manager import redact_sensitive_text

_RECENT_TRACES: dict[str, dict[str, Any]] = {}


@dataclass
class ExecutionTraceRecorder:
    task_id: str
    trace_id: str
    started_at: float = field(default_factory=time.perf_counter)
    model_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    state_transitions: list[dict[str, Any]] = field(default_factory=list)
    compactions: list[dict[str, Any]] = field(default_factory=list)
    retries: list[dict[str, Any]] = field(default_factory=list)
    verification_events: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    last_rtsi_state: str = ""

    def record_model_call(
        self,
        *,
        step: int,
        role: str,
        cloud: bool,
        model: str | None,
        latency_ms: float,
        has_images: bool,
        tool_selected: str | None = None,
    ) -> None:
        self.model_calls.append({
            "step": step,
            "role": role,
            "cloud": cloud,
            "model": model or "default",
            "latency_ms": round(latency_ms, 2),
            "has_images": has_images,
            "tool_selected": tool_selected or "",
        })

    def record_tool_event(
        self,
        *,
        step: int,
        tool_id: str,
        success: bool,
        observation_chars: int,
        duration_ms: float,
        outcome: str = "",
        error: str = "",
        rtsi_state: str = "",
    ) -> None:
        self.tool_events.append({
            "step": step,
            "tool_id": tool_id,
            "success": success,
            "observation_chars": observation_chars,
            "duration_ms": round(duration_ms, 2),
            "outcome": redact_sensitive_text(outcome)[:120],
            "error": redact_sensitive_text(error)[:160],
        })
        if rtsi_state and rtsi_state != self.last_rtsi_state:
            self.state_transitions.append({
                "step": step,
                "from": self.last_rtsi_state or "NONE",
                "to": rtsi_state,
            })
            self.last_rtsi_state = rtsi_state

    def record_compaction(self, *, step: int, kind: str, before_chars: int, after_chars: int) -> None:
        self.compactions.append({
            "step": step,
            "kind": kind,
            "before_chars": before_chars,
            "after_chars": after_chars,
        })

    def record_retry(self, *, step: int, reason: str, recovered: bool) -> None:
        self.retries.append({
            "step": step,
            "reason": redact_sensitive_text(reason)[:160],
            "recovered": recovered,
        })

    def record_verification(self, *, source: str, passed: bool, details: dict[str, Any]) -> None:
        safe_details = {
            k: redact_sensitive_text(str(v))[:200] if isinstance(v, str) else v
            for k, v in (details or {}).items()
        }
        self.verification_events.append({
            "source": source,
            "passed": passed,
            "details": safe_details,
        })

    def record_failure(self, *, step: int, kind: str, message: str) -> None:
        self.failures.append({
            "step": step,
            "kind": kind,
            "message": redact_sensitive_text(message)[:220],
        })

    def finalize(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["total_elapsed_ms"] = round((time.perf_counter() - self.started_at) * 1000, 2)
        payload.pop("started_at", None)
        payload.pop("last_rtsi_state", None)
        _RECENT_TRACES[self.trace_id] = payload
        if len(_RECENT_TRACES) > 50:
            oldest = next(iter(_RECENT_TRACES))
            if oldest != self.trace_id:
                _RECENT_TRACES.pop(oldest, None)
        return payload


def get_recorded_trace(trace_id: str) -> dict[str, Any] | None:
    return _RECENT_TRACES.get(trace_id)
