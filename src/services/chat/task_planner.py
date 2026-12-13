"""
Structured Task Planner for Basket autonomous agent workflows.

Analyzes user objectives, extracts constraints and required capabilities,
identifies potentially irreversible or human-in-the-loop operations, estimates
complexity, and decomposes multi-step requests into dependency-ordered subtasks
with measurable verification conditions.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable

_CLAUSE_SPLIT_RE = re.compile(
    r"\s*(?:,?\s+\band\s+then\b|,?\s+\bthen\b|;\s+|\.\s+|,?\s+\band\s+(?=(?:extract|find|read|compare|calculate|create|set|send|submit|filter|sort|open|check|summarize|save|write|verify|navigate)\b)|,\s+(?=(?:extract|find|read|compare|calculate|create|set|send|submit|filter|sort|open|check|summarize|save)\b)|,\s+and\s+)\s*",
    re.IGNORECASE,
)

_IRREVERSIBLE_RE = re.compile(
    r"\b(pay|purchase|buy|place\s+order|checkout|delete|remove|erase|send|submit|publish|transfer|withdraw|book|reserve|subscribe|unsubscribe)\b",
    re.IGNORECASE,
)

_HITL_RE = re.compile(
    r"\b(login|log\s+in|sign\s+in|password|otp|2fa|captcha|confirm|ask\s+me|choose\s+for\s+me)\b",
    re.IGNORECASE,
)

_CAPABILITY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("google", re.compile(r"\b(gmail|email|inbox|calendar|drive|docs?|sheets?|spreadsheet|tasks?|contacts?|free/busy)\b", re.IGNORECASE)),
    ("desktop", re.compile(r"\b(notepad|vscode|explorer|terminal|window|desktop|ui\s+element|button\s+in)\b", re.IGNORECASE)),
    ("productivity", re.compile(r"\b(reminder|calendar|schedule|todo|task|alarm|event|habit)\b", re.IGNORECASE)),
    ("files", re.compile(r"\b(file|document|pdf|folder|directory|bill|invoice|receipt|read\s+my|disk|path)\b", re.IGNORECASE)),
    ("system", re.compile(r"\b(os|system|cpu|memory|process|command|powershell|terminal|volume|app|audio|battery|disk|service)\b", re.IGNORECASE)),
    ("web", re.compile(r"\b(search\s+web|web\s+search|fetch|http|latest\s+version|news|weather|article)\b", re.IGNORECASE)),
    ("browser", re.compile(r"\b(chrome|browser|rtsi|website|site|webpage|tab|url|amazon|youtube|github|pypi|search\s+.*online|price)\b|https?://", re.IGNORECASE)),
    ("memory", re.compile(r"\b(remember|note|memory|notes|earlier|previous\s+chat)\b", re.IGNORECASE)),
)


@dataclass
class Subtask:
    id: str
    description: str
    dependencies: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | in_progress | completed | failed | blocked
    required_capability: str = "general"
    input_data: dict[str, Any] = field(default_factory=dict)
    expected_outcome: str = ""
    verification_condition: str = ""
    evidence_refs: list[str] = field(default_factory=list)
    failure_info: str = ""
    potentially_irreversible: bool = False
    requires_user_intervention: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TaskPlan:
    objective: str
    complexity: str = "simple"  # simple | moderate | complex
    constraints: list[str] = field(default_factory=list)
    required_capabilities: list[str] = field(default_factory=list)
    subtasks: list[Subtask] = field(default_factory=list)
    replan_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "complexity": self.complexity,
            "constraints": list(self.constraints),
            "required_capabilities": list(self.required_capabilities),
            "subtasks": [s.to_dict() for s in self.subtasks],
            "replan_count": self.replan_count,
        }


def detect_capabilities(text: str) -> list[str]:
    caps: list[str] = []
    for cap, pat in _CAPABILITY_RULES:
        if pat.search(text or "") and cap not in caps:
            caps.append(cap)
    return caps or ["general"]


def extract_constraints(text: str) -> list[str]:
    constraints: list[str] = []
    raw = str(text or "").strip()
    for match in re.finditer(
        r"\b(?:under|below|less\s+than|at\s+most|within|before|after|only|without|latest\s+stable)\s+[^,.;]+",
        raw,
        re.IGNORECASE,
    ):
        c = " ".join(match.group(0).split())[:80]
        if c and c not in constraints:
            constraints.append(c)
    return constraints[:6]


def estimate_complexity(user_query: str) -> str:
    q = str(user_query or "").strip()
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(q) if c.strip()]
    caps = detect_capabilities(q)
    if len(clauses) >= 3 or len(caps) >= 3 or (len(clauses) >= 2 and len(q) > 90):
        return "complex"
    if len(clauses) == 2 or len(caps) == 2 or bool(re.search(r"\b(compare|extract|verify|filter|sort)\b", q, re.I)):
        return "moderate"
    return "simple"


def build_deterministic_plan(user_query: str, *, mode: str = "auto") -> TaskPlan:
    """
    Build a structured, valid DAG TaskPlan deterministically from the user objective.
    Used directly for fast turns and as a reliable fallback if Planner LLM fails.
    """
    objective = str(user_query or "").strip()
    clauses = [c.strip(" .;") for c in _CLAUSE_SPLIT_RE.split(objective) if c.strip(" .;")]
    if not clauses:
        clauses = [objective or "Complete user request"]

    constraints = extract_constraints(objective)
    caps = detect_capabilities(objective)
    if mode == "rtsi" and "browser" not in caps:
        caps.insert(0, "browser")

    subtasks: list[Subtask] = []
    prev_id: str | None = None

    for idx, clause in enumerate(clauses[:6], start=1):
        sid = f"t{idx}"
        clause_caps = detect_capabilities(clause)
        req_cap = "browser" if mode == "rtsi" else clause_caps[0]
        if req_cap == "general" and caps:
            req_cap = caps[0]

        is_irrev = bool(_IRREVERSIBLE_RE.search(clause))
        needs_hitl = bool(_HITL_RE.search(clause)) or is_irrev

        verif = f"Verified result/postcondition observed for: {clause[:90]}"
        if "extract" in clause.lower() or re.search(r"\b(amount|due\s+date|price|version|specs)\b", clause, re.I):
            verif = f"Exact requested values extracted with source URL/document for: {clause[:75]}"
        elif "reminder" in clause.lower() or "calendar" in clause.lower():
            verif = f"Reminder/event creation confirmed by tool output for: {clause[:75]}"
        elif "search" in clause.lower() or "find" in clause.lower():
            verif = f"Results page/document inspected and evidence captured for: {clause[:75]}"

        subtasks.append(
            Subtask(
                id=sid,
                description=clause,
                dependencies=[prev_id] if prev_id else [],
                status="pending",
                required_capability=req_cap,
                input_data={"query": clause},
                expected_outcome=f"Completed: {clause[:100]}",
                verification_condition=verif,
                potentially_irreversible=is_irrev,
                requires_user_intervention=needs_hitl,
            )
        )
        prev_id = sid

    # Append explicit verification subtask for complex multi-step workflows
    complexity = estimate_complexity(objective)
    if complexity == "complex" and len(subtasks) >= 2:
        ver_id = f"t{len(subtasks) + 1}"
        subtasks.append(
            Subtask(
                id=ver_id,
                description="Verify extracted values and final outcome against user criteria",
                dependencies=[prev_id] if prev_id else [],
                status="pending",
                required_capability="verification",
                expected_outcome="All acceptance criteria verified with evidence/URLs",
                verification_condition="Confirmed all prior subtasks satisfied original objective cleanly",
            )
        )

    return TaskPlan(
        objective=objective,
        complexity=complexity,
        constraints=constraints,
        required_capabilities=caps,
        subtasks=subtasks,
    )


def _validate_subtask_dag(subtasks: list[Subtask]) -> list[Subtask]:
    """Keep only valid acyclic dependencies."""
    seen: set[str] = set()
    cleaned: list[Subtask] = []
    for s in subtasks:
        valid_deps = [d for d in s.dependencies if d in seen and d != s.id]
        s.dependencies = valid_deps
        seen.add(s.id)
        cleaned.append(s)
    return cleaned


async def create_task_plan(
    user_query: str,
    *,
    mode: str = "auto",
    planner_llm_fn: Callable[[str], Awaitable[str]] | None = None,
) -> TaskPlan:
    """
    Create a structured TaskPlan. Uses the configured Planner LLM hook on moderate/complex
    tasks when provided, validating output cleanly and falling back to deterministic decomposition.
    """
    base_plan = build_deterministic_plan(user_query, mode=mode)
    if planner_llm_fn is None or base_plan.complexity == "simple":
        return base_plan

    prompt = (
        "Decompose this user objective into a concise JSON task plan.\n"
        f"Objective: {user_query}\n"
        f"Detected capabilities: {base_plan.required_capabilities}\n"
        "Return ONLY JSON with keys: constraints (string[]), subtasks (array of "
        "{id, description, dependencies, required_capability, expected_outcome, "
        "verification_condition, potentially_irreversible, requires_user_intervention}). "
        "Keep subtasks <= 6."
    )
    try:
        raw = await planner_llm_fn(prompt)
        match = re.search(r"\{.*\}", str(raw or ""), re.DOTALL)
        if not match:
            return base_plan
        parsed = json.loads(match.group(0))
        raw_subtasks = parsed.get("subtasks") or []
        if not isinstance(raw_subtasks, list) or not raw_subtasks:
            return base_plan

        parsed_subtasks: list[Subtask] = []
        for idx, item in enumerate(raw_subtasks[:7], start=1):
            if not isinstance(item, dict) or not str(item.get("description") or "").strip():
                continue
            sid = str(item.get("id") or f"t{idx}").strip()
            parsed_subtasks.append(
                Subtask(
                    id=sid,
                    description=str(item.get("description") or "").strip()[:180],
                    dependencies=[str(d) for d in (item.get("dependencies") or []) if d],
                    status="pending",
                    required_capability=str(item.get("required_capability") or "general").strip(),
                    input_data=dict(item.get("input_data") or {}),
                    expected_outcome=str(item.get("expected_outcome") or "").strip()[:160],
                    verification_condition=str(item.get("verification_condition") or "").strip()[:160],
                    potentially_irreversible=bool(item.get("potentially_irreversible", False)),
                    requires_user_intervention=bool(item.get("requires_user_intervention", False)),
                )
            )
        if not parsed_subtasks:
            return base_plan

        return TaskPlan(
            objective=base_plan.objective,
            complexity=base_plan.complexity,
            constraints=[str(c)[:100] for c in (parsed.get("constraints") or base_plan.constraints)[:6]],
            required_capabilities=base_plan.required_capabilities,
            subtasks=_validate_subtask_dag(parsed_subtasks),
        )
    except Exception:
        return base_plan
