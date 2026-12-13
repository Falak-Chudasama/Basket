"""
Durable Task Execution Ledger for Basket agent workflows.

Preserves user goal, safety policies, plan state, extracted facts, source URLs,
browser state, unresolved dependencies, and recovery attempts independently of
transient LLM message history compaction.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from src.services.chat.observation_manager import redact_sensitive_text

_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")


@dataclass
class LedgerActionEntry:
    step: int
    tool_id: str
    args_summary: str
    success: bool
    outcome: str
    result_summary: str
    url: str = ""


@dataclass
class TaskLedger:
    task_id: str = field(default_factory=lambda: str(uuid.uuid4())[:12])
    trace_id: str = field(default_factory=lambda: str(uuid.uuid4())[:12])
    goal: str = ""
    safety_policies: list[str] = field(default_factory=list)
    plan_subtasks: list[dict[str, Any]] = field(default_factory=list)
    completed_actions: list[LedgerActionEntry] = field(default_factory=list)
    extracted_facts: list[dict[str, str]] = field(default_factory=list)
    source_urls: list[str] = field(default_factory=list)
    browser_state: dict[str, Any] = field(default_factory=dict)
    unresolved_dependencies: list[str] = field(default_factory=list)
    recovery_history: list[dict[str, Any]] = field(default_factory=list)
    rtsi_outcome: dict[str, Any] | None = None
    budget_exhausted_reason: str = ""
    partial_completion_reason: str = ""

    def add_source_url(self, url: str) -> None:
        clean = str(url or "").strip()
        if not clean or clean.startswith(("about:", "chrome:", "javascript:", "data:")):
            return
        if clean not in self.source_urls:
            self.source_urls.append(clean)
            if len(self.source_urls) > 20:
                self.source_urls = self.source_urls[-20:]

    def add_fact(self, fact: str, source_url: str = "") -> None:
        clean = redact_sensitive_text(" ".join(str(fact or "").split()))[:320]
        if not clean:
            return
        item = {"fact": clean, "source_url": str(source_url or "").strip()}
        if item not in self.extracted_facts:
            self.extracted_facts.append(item)
            if len(self.extracted_facts) > 30:
                self.extracted_facts = self.extracted_facts[-30:]

    def record_recovery(self, step: int, issue: str, action: str, resolved: bool) -> None:
        self.recovery_history.append({
            "step": step,
            "issue": redact_sensitive_text(issue)[:160],
            "action": redact_sensitive_text(action)[:160],
            "resolved": resolved,
        })
        if len(self.recovery_history) > 15:
            self.recovery_history = self.recovery_history[-15:]

    def record_tool_step(
        self,
        *,
        step: int,
        tool_id: str,
        arguments: dict[str, Any],
        tool_result: dict[str, Any],
    ) -> None:
        if tool_id in ("terminate", "reset"):
            return

        args_summary = redact_sensitive_text(json.dumps(arguments or {}, ensure_ascii=False))[:140]
        success = bool(tool_result.get("success", False))
        msg = redact_sensitive_text(str(tool_result.get("message") or ""))[:180]
        err = redact_sensitive_text(str(tool_result.get("error") or ""))[:140]
        res_obj = tool_result.get("result")

        current_url = ""
        current_title = ""
        key_summary = msg

        if isinstance(res_obj, dict):
            # Capture RTSI outcome verbatim for final synthesis
            if isinstance(res_obj.get("rtsi_outcome"), dict):
                self.rtsi_outcome = dict(res_obj["rtsi_outcome"])
                for u in self.rtsi_outcome.get("evidence_urls") or []:
                    self.add_source_url(str(u))
                if self.rtsi_outcome.get("final_url"):
                    current_url = str(self.rtsi_outcome["final_url"])
                if self.rtsi_outcome.get("summary"):
                    self.add_fact(str(self.rtsi_outcome["summary"]), current_url)
                    key_summary = str(self.rtsi_outcome["summary"])[:220]
                if self.rtsi_outcome.get("failure_reason"):
                    self.partial_completion_reason = str(self.rtsi_outcome["failure_reason"])

            meta = res_obj.get("observation_meta") or res_obj.get("page") or {}
            if isinstance(meta, dict):
                current_url = str(meta.get("url") or current_url or "")
                current_title = str(meta.get("title") or current_title or "")
            current_url = str(res_obj.get("url") or current_url or "")
            current_title = str(res_obj.get("title") or current_title or "")

            if res_obj.get("observation_id") is not None:
                self.browser_state["observation_id"] = res_obj.get("observation_id")
            if current_url:
                self.browser_state["url"] = current_url
                self.add_source_url(current_url)
            if current_title:
                self.browser_state["title"] = current_title
            if res_obj.get("tab_id") is not None:
                self.browser_state["tab_id"] = res_obj.get("tab_id")

            # Extract URLs and concise facts from text/results
            for text_key in ("text", "summary", "state_change_text"):
                val = res_obj.get(text_key)
                if isinstance(val, str) and val.strip():
                    for found_url in _URL_RE.findall(val)[:4]:
                        self.add_source_url(found_url)
                    if text_key == "text" and tool_id.endswith(("read-text", "get-chunk", "read", "fetch")):
                        snippet = " ".join(val.split())[:260]
                        self.add_fact(snippet, current_url)
                    if len(key_summary) < 80:
                        key_summary = redact_sensitive_text(" ".join(val.split()))[:200]

        elif isinstance(res_obj, str) and res_obj.strip():
            for found_url in _URL_RE.findall(res_obj)[:4]:
                self.add_source_url(found_url)
            key_summary = redact_sensitive_text(" ".join(res_obj.split()))[:200]

        rtsi_meta = tool_result.get("rtsi")
        if isinstance(rtsi_meta, dict):
            self.browser_state["state"] = rtsi_meta.get("state")
            self.browser_state["browser_actions"] = rtsi_meta.get("step")

        outcome = "ok" if success else f"error:{err or 'failed'}"
        if not success and err:
            self.record_recovery(step, err, f"tool={tool_id}", resolved=False)
            key_summary = f"ERROR({err}): {msg}"[:220]
        elif self.recovery_history and not self.recovery_history[-1]["resolved"]:
            self.recovery_history[-1]["resolved"] = True

        self.completed_actions.append(
            LedgerActionEntry(
                step=step,
                tool_id=tool_id,
                args_summary=args_summary,
                success=success,
                outcome=outcome,
                result_summary=key_summary,
                url=current_url,
            )
        )

    def render_compaction_brief(self) -> str:
        """Compact, lossless task-state brief injected when message history compacts."""
        lines: list[str] = ["[DURABLE TASK LEDGER]"]
        if self.goal:
            lines.append(f"Goal: {self.goal}")
        if self.safety_policies:
            lines.append("Safety Policies: " + " | ".join(self.safety_policies[:4]))
        if self.plan_subtasks:
            done_n = sum(1 for s in self.plan_subtasks if s.get("status") == "completed")
            pending = [f"{s.get('id')}:{s.get('description')}" for s in self.plan_subtasks if s.get("status") in ("pending", "in_progress")]
            lines.append(f"Plan: {done_n}/{len(self.plan_subtasks)} subtasks done; active={pending[:3]}")
        if self.browser_state:
            bs = ", ".join(f"{k}={v}" for k, v in self.browser_state.items() if v is not None)
            lines.append(f"Browser State: {bs}")
        if self.source_urls:
            lines.append("Source URLs: " + ", ".join(self.source_urls[-6:]))
        if self.extracted_facts:
            facts = "; ".join(f["fact"][:140] for f in self.extracted_facts[-6:])
            lines.append(f"Extracted Findings: {facts}")
        if self.completed_actions:
            act_lines = [
                f"#{a.step} {a.tool_id} ({a.outcome}): {a.result_summary[:100]}"
                for a in self.completed_actions[-10:]
            ]
            lines.append("Action History:\n  " + "\n  ".join(act_lines))
        if self.unresolved_dependencies:
            lines.append("Unresolved Dependencies: " + "; ".join(self.unresolved_dependencies[:4]))
        if self.recovery_history:
            rec = "; ".join(
                f"step {r['step']}: {r['issue']} -> {'resolved' if r['resolved'] else 'open'}"
                for r in self.recovery_history[-4:]
            )
            lines.append(f"Recovery History: {rec}")
        if self.budget_exhausted_reason:
            lines.append(f"Budget Notice: {self.budget_exhausted_reason}")
        return "\n".join(lines)

    def render_final_context(self) -> str:
        """Full structured workflow ledger used to synthesize an accurate, evidence-backed reply."""
        sections: list[str] = []
        if self.goal:
            sections.append(f"Original User Goal: {self.goal}")
        if self.rtsi_outcome:
            cstatus = self.rtsi_outcome.get("completion_status") or self.rtsi_outcome.get("status")
            sections.append(f"Browser Task Completion Status: {cstatus}")
            if self.rtsi_outcome.get("summary"):
                sections.append(f"Reported Summary: {self.rtsi_outcome['summary']}")
            if self.rtsi_outcome.get("failure_reason"):
                sections.append(f"Failure / Incomplete Reason: {self.rtsi_outcome['failure_reason']}")
        if self.budget_exhausted_reason:
            sections.append(f"Execution Limit Reached: {self.budget_exhausted_reason}")
        if self.partial_completion_reason and not (self.rtsi_outcome and self.rtsi_outcome.get("failure_reason")):
            sections.append(f"Incomplete Details: {self.partial_completion_reason}")
        if self.source_urls:
            sections.append("Visited / Source URLs:\n- " + "\n- ".join(self.source_urls))
        if self.extracted_facts:
            fact_lines = [
                f"- {f['fact']}" + (f" [source: {f['source_url']}]" if f.get("source_url") else "")
                for f in self.extracted_facts
            ]
            sections.append("Verified Findings:\n" + "\n".join(fact_lines))
        if self.completed_actions:
            step_lines = [
                f"- Step {a.step} `{a.tool_id}` ({a.args_summary}) -> {a.outcome}: {a.result_summary}"
                for a in self.completed_actions
            ]
            sections.append("Complete Execution Log:\n" + "\n".join(step_lines))
        if self.unresolved_dependencies:
            sections.append("Pending / Unexecuted Steps:\n- " + "\n- ".join(self.unresolved_dependencies))
        return "\n\n".join(sections)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
