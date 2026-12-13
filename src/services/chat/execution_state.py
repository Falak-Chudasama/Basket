"""
Persistent Execution-State Management for Basket agent tasks.

Synchronizes the active TaskPlan, TaskLedger, browser state, deduplicated operation
tracking, re-planning upon failures/changed assumptions, and resumable checkpoints.
"""
from __future__ import annotations

import copy
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from src.services.chat.task_ledger import TaskLedger
from src.services.chat.task_planner import Subtask, TaskPlan, build_deterministic_plan

logger = logging.getLogger(__name__)

_MEMORY_CHECKPOINTS: dict[str, dict[str, Any]] = {}


def _is_mutating_tool(tool_id: str) -> bool:
    """Only deduplicate explicit state-mutating actions, never reads or status queries."""
    suffix = str(tool_id or "").split("--")[-1]
    return suffix in (
        "click",
        "type-text",
        "fill-form",
        "set-checked",
        "select-option",
        "create-reminder",
        "create-task",
        "add-event",
        "write",
        "write-file",
        "delete",
        "delete-file",
        "run-command",
        "send",
    )


def _is_read_only_tool(tool_id: str) -> bool:
    suffix = str(tool_id or "").split("--")[-1]
    return suffix in (
        "refresh-page",
        "find-in-page",
        "read-text",
        "take-screenshot",
        "list-tabs",
        "bridge-status",
        "get-chunk",
        "read",
        "list",
        "get-os-info",
        "status",
        "fetch",
        "search",
    )


def _tool_capability(tool_id: str) -> str:
    parts = str(tool_id or "").split("--")
    if len(parts) >= 2 and parts[0] == "root":
        return parts[1]
    return "general"


def _signature(tool_id: str, arguments: dict[str, Any], obs_id: Any = None) -> str:
    norm_args = json.dumps(
        {k: v for k, v in sorted((arguments or {}).items()) if k not in ("confirm_token",)},
        sort_keys=True,
        ensure_ascii=False,
    )
    return f"{tool_id}|{norm_args}|{obs_id}"


@dataclass
class ExecutionState:
    plan: TaskPlan
    ledger: TaskLedger
    application: str = "quince"
    chat_id: str = ""
    executed_mutations: dict[str, dict[str, Any]] = field(default_factory=dict)
    blocked_signatures: set[str] = field(default_factory=set)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        self._sync_ledger_plan()

    def _sync_ledger_plan(self) -> None:
        self.ledger.plan_subtasks = [s.to_dict() for s in self.plan.subtasks]
        self.ledger.unresolved_dependencies = [
            f"{s.id}: {s.description} ({s.status})"
            for s in self.plan.subtasks
            if s.status in ("pending", "in_progress", "blocked", "failed")
        ]

    def get_subtask(self, subtask_id: str) -> Subtask | None:
        for s in self.plan.subtasks:
            if s.id == subtask_id:
                return s
        return None

    def next_ready_subtask(self) -> Subtask | None:
        """Return first pending/in_progress subtask whose dependencies are completed."""
        completed_ids = {s.id for s in self.plan.subtasks if s.status == "completed"}
        for s in self.plan.subtasks:
            if s.status == "in_progress":
                return s
        for s in self.plan.subtasks:
            if s.status == "pending" and all(dep in completed_ids for dep in s.dependencies):
                s.status = "in_progress"
                self._sync_ledger_plan()
                return s
        return None

    def is_duplicate_operation(self, tool_id: str, arguments: dict[str, Any]) -> bool:
        """Prevent duplicate execution of an already-succeeded identical mutation on the same state."""
        if not _is_mutating_tool(tool_id):
            return False
        obs_id = self.ledger.browser_state.get("observation_id")
        sig = _signature(tool_id, arguments, obs_id=obs_id)
        if sig in self.blocked_signatures:
            return True
        prev = self.executed_mutations.get(sig)
        return bool(prev and prev.get("success") is True)

    def advance_from_tool_step(
        self,
        *,
        tool_id: str,
        arguments: dict[str, Any],
        tool_result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Update subtask execution state and handle failure recovery/replanning."""
        self.updated_at = time.time()
        obs_id = self.ledger.browser_state.get("observation_id")
        sig = _signature(tool_id, arguments, obs_id=obs_id)
        success = bool(tool_result.get("success", False))
        terminate = bool(tool_result.get("terminate", False))

        if not _is_read_only_tool(tool_id) and tool_id not in ("root--browser", "terminate", "reset", "root--chat"):
            self.executed_mutations[sig] = {"success": success, "tool_id": tool_id, "at": self.updated_at}

        active = self.next_ready_subtask()
        if active is None:
            self._sync_ledger_plan()
            return None

        res_obj = tool_result.get("result") if isinstance(tool_result.get("result"), dict) else {}
        if res_obj.get("url"):
            url = str(res_obj["url"])
            if url not in active.evidence_refs:
                active.evidence_refs.append(url)
        for u in (self.ledger.source_urls or [])[-2:]:
            if u not in active.evidence_refs:
                active.evidence_refs.append(u)

        rtsi_outcome = res_obj.get("rtsi_outcome") if isinstance(res_obj.get("rtsi_outcome"), dict) else None
        if rtsi_outcome is not None:
            cstatus = rtsi_outcome.get("completion_status") or rtsi_outcome.get("status")
            if cstatus in ("completed", "success"):
                # Mark browser/dependent subtasks completed up to verification
                for s in self.plan.subtasks:
                    if s.status in ("pending", "in_progress") and s.required_capability in ("browser", "general", "verification"):
                        s.status = "completed"
                        for u in rtsi_outcome.get("evidence_urls") or []:
                            if u not in s.evidence_refs:
                                s.evidence_refs.append(str(u))
            elif cstatus == "blocked":
                active.status = "blocked"
                active.failure_info = str(rtsi_outcome.get("failure_reason") or rtsi_outcome.get("summary") or "Blocked")
            elif cstatus in ("partially_completed", "failed"):
                active.status = "failed"
                active.failure_info = str(rtsi_outcome.get("failure_reason") or rtsi_outcome.get("summary") or "Incomplete")
                self._replan_after_failure(active)
            self._sync_ledger_plan()
            return self.plan.to_dict()

        # Non-category leaf tool execution advances matching subtask cleanly
        was_category = bool(tool_result.get("was_category_call", False))
        if not success:
            err = str(tool_result.get("error") or tool_result.get("message") or "Tool error")
            if tool_result.get("recoverable") is False:
                active.status = "failed"
                active.failure_info = err[:200]
                self._replan_after_failure(active)
        elif terminate or (
            not was_category
            and not _is_read_only_tool(tool_id)
            and _tool_capability(tool_id) == active.required_capability
        ):
            active.status = "completed"
        elif (
            _is_read_only_tool(tool_id)
            and active.required_capability in ("files", "web", "memory", "system", "verification", "general")
            and bool(res_obj)
        ):
            # Mark extraction/read subtask complete when real content/data was retrieved
            if any(res_obj.get(k) for k in ("text", "content", "results", "data", "summary")):
                active.status = "completed"

        # If RTSI stayed in DECIDE for another step on a browser subtask, keep browser subtask in_progress
        self._sync_ledger_plan()
        return self.plan.to_dict()

    def _replan_after_failure(self, failed_subtask: Subtask) -> None:
        """Mark downstream dependents blocked or insert an alternative fallback strategy."""
        if self.plan.replan_count >= 2:
            for s in self.plan.subtasks:
                if failed_subtask.id in s.dependencies and s.status == "pending":
                    s.status = "blocked"
                    s.failure_info = f"Blocked by failed dependency {failed_subtask.id}"
            return

        self.plan.replan_count += 1
        # Insert deterministic fallback step when browser/web/files attempt fails
        alt_cap = "web" if failed_subtask.required_capability == "browser" else (
            "browser" if failed_subtask.required_capability == "web" else failed_subtask.required_capability
        )
        alt_id = f"{failed_subtask.id}_alt{self.plan.replan_count}"
        alt_subtask = Subtask(
            id=alt_id,
            description=f"Alternative recovery for: {failed_subtask.description[:120]}",
            dependencies=list(failed_subtask.dependencies),
            status="pending",
            required_capability=alt_cap,
            expected_outcome=failed_subtask.expected_outcome,
            verification_condition=failed_subtask.verification_condition,
        )
        idx = self.plan.subtasks.index(failed_subtask)
        self.plan.subtasks.insert(idx + 1, alt_subtask)
        for later in self.plan.subtasks[idx + 2 :]:
            if failed_subtask.id in later.dependencies:
                later.dependencies = [alt_id if d == failed_subtask.id else d for d in later.dependencies]

    def active_execution_directive(self) -> str:
        """Render concise live execution plan directive for the active step."""
        active = self.next_ready_subtask()
        if not active:
            return ""
        done_n = sum(1 for s in self.plan.subtasks if s.status == "completed")
        total_n = len(self.plan.subtasks)
        if total_n <= 1 and self.plan.complexity == "simple":
            return ""
        return (
            f"[EXECUTION PLAN {done_n}/{total_n} done] Active Subtask `{active.id}` "
            f"(capability={active.required_capability}): {active.description}. "
            f"Verification required: {active.verification_condition}."
        )

    def to_checkpoint(self) -> dict[str, Any]:
        return {
            "application": self.application,
            "chat_id": self.chat_id,
            "task_id": self.ledger.task_id,
            "trace_id": self.ledger.trace_id,
            "plan": self.plan.to_dict(),
            "ledger": self.ledger.to_dict(),
            "executed_mutations": copy.deepcopy(self.executed_mutations),
            "updated_at": self.updated_at,
        }


def save_execution_checkpoint(state: ExecutionState) -> None:
    """Persist checkpoint in memory and best-effort MongoDB collection without blocking."""
    key = f"{state.application}:{state.chat_id or state.ledger.task_id}"
    payload = state.to_checkpoint()
    _MEMORY_CHECKPOINTS[key] = payload
    if len(_MEMORY_CHECKPOINTS) > 100:
        oldest = next(iter(_MEMORY_CHECKPOINTS))
        if oldest != key:
            _MEMORY_CHECKPOINTS.pop(oldest, None)

    try:
        from src.services.db.db import get_db
        db = get_db()
        if db is not None:
            coll = db[f"{state.application}.task_checkpoints"]
            coll.update_one(
                {"checkpoint_key": key},
                {"$set": {"checkpoint_key": key, **payload}},
                upsert=True,
            )
    except Exception as exc:
        logger.debug("Mongo checkpoint save skipped: %s", exc)


def load_execution_checkpoint(application: str, key_suffix: str) -> dict[str, Any] | None:
    key = f"{application}:{key_suffix}"
    if key in _MEMORY_CHECKPOINTS:
        return copy.deepcopy(_MEMORY_CHECKPOINTS[key])
    try:
        from src.services.db.db import get_db
        db = get_db()
        if db is not None:
            doc = db[f"{application}.task_checkpoints"].find_one({"checkpoint_key": key}, {"_id": 0})
            if isinstance(doc, dict):
                return doc
    except Exception as exc:
        logger.debug("Mongo checkpoint load skipped: %s", exc)
    return None
