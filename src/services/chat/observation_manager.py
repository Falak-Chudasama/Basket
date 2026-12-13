"""
Structured, field-aware observation formatting and chunked retrieval for Basket.

Prevents silent loss of prices, search results, refs, focus/modal state, or
trailing page content when tool outputs exceed the per-turn observation budget.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from src.core.configs import AGENT_OBSERVATION_MAX_CHARS

INTERNAL_CHUNK_TOOL_NAME = "basket--observation--get-chunk"

INTERNAL_CHUNK_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": INTERNAL_CHUNK_TOOL_NAME,
        "description": (
            "Retrieve remaining chunks or search inside a previously buffered large "
            "page observation without re-running browser actions."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chunk_id": {
                    "type": "string",
                    "description": "Buffer identifier shown in the observation notice (e.g. 'obs_1').",
                },
                "chunk_index": {
                    "type": "integer",
                    "description": "Zero-based chunk index to fetch (default 1).",
                },
                "query": {
                    "type": "string",
                    "description": "Optional keyword filter to extract matching lines across all chunks.",
                },
            },
            "required": ["chunk_id"],
        },
    },
}

_SECRET_PATTERNS = (
    (re.compile(r"\b(AIza[0-9A-Za-z_-]{20,})\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(sk-[0-9A-Za-z_-]{16,})\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(ghp_[0-9A-Za-z]{20,})\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._-]{16,}"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(r"(?i)\b((?:password|passwd|passcode|otp|cvv|cvc|pin|api[_-]?key|secret|access[_-]?token)\s*[:=]\s*)(?!\[REDACTED)([^\s,;\"'&]+)"),
        r"\1[REDACTED]",
    ),
)

_HIGH_SIGNAL_LINE_RE = re.compile(
    r"(?i)(?:[$₹€£]\s?\d|\b(?:price|total|due|version|release|stable|rating|in stock|out of stock|heading|error|warning|modal|dialog)\b|\[(?:PAGE|VIEWPORT|FOCUS|MODAL|RECOVERY|HINT)\])"
)
_REF_LINE_RE = re.compile(r"^\s*\[(?:f\d+\.)?e\d+\]")


def redact_sensitive_text(text: str) -> str:
    """Redact API keys, bearer tokens, passwords, OTPs, and card CVVs from text."""
    out = str(text or "")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


@dataclass
class BufferedObservation:
    chunk_id: str
    source_tool: str
    observation_id: int | None
    full_text: str
    chunks: list[str]
    url: str = ""
    title: str = ""


@dataclass
class ObservationBuffer:
    """Holds large tool observations per turn so the model can fetch omitted sections."""

    chunk_size: int = 3200
    _counter: int = 0
    _entries: dict[str, BufferedObservation] = field(default_factory=dict)

    def has_chunks(self) -> bool:
        return bool(self._entries)

    def store(
        self,
        text: str,
        *,
        source_tool: str,
        observation_id: int | None = None,
        url: str = "",
        title: str = "",
    ) -> BufferedObservation:
        self._counter += 1
        cid = f"obs_{self._counter}"
        clean = redact_sensitive_text(text)
        chunks = [
            clean[i : i + self.chunk_size]
            for i in range(0, len(clean), self.chunk_size)
        ] or [""]
        entry = BufferedObservation(
            chunk_id=cid,
            source_tool=source_tool,
            observation_id=observation_id,
            full_text=clean,
            chunks=chunks,
            url=url,
            title=title,
        )
        self._entries[cid] = entry
        # Bound memory per turn to latest 16 large buffers
        if len(self._entries) > 16:
            oldest_key = next(iter(self._entries))
            if oldest_key != cid:
                self._entries.pop(oldest_key, None)
        return entry

    def get_chunk(self, chunk_id: str, chunk_index: int = 1, query: str = "") -> dict[str, Any]:
        cid = str(chunk_id or "").strip()
        if cid.lower() == "latest" and self._entries:
            entry = list(self._entries.values())[-1]
        else:
            entry = self._entries.get(cid)
        if entry is None:
            avail = list(self._entries.keys())
            return {
                "success": False,
                "error": "chunk_not_found",
                "message": f"Buffered observation '{chunk_id}' was not found. Available chunks: {avail or 'none'}.",
                "available_chunks": avail,
            }

        clean_query = str(query or "").strip()
        if clean_query:
            q_lower = clean_query.lower()
            matched = [line for line in entry.full_text.splitlines() if q_lower in line.lower()]
            joined = "\n".join(matched[:40])
            if len(joined) > self.chunk_size:
                joined = joined[: self.chunk_size] + "\n... [more matches exist]"
            return {
                "success": True,
                "terminate": False,
                "result": {
                    "chunk_id": entry.chunk_id,
                    "observation_id": entry.observation_id,
                    "url": entry.url,
                    "title": entry.title,
                    "query": clean_query,
                    "match_count": len(matched),
                    "text": joined or "(no matching lines)",
                },
            }

        idx = max(0, min(int(chunk_index), len(entry.chunks) - 1))
        return {
            "success": True,
            "terminate": False,
            "result": {
                "chunk_id": entry.chunk_id,
                "chunk_index": idx,
                "total_chunks": len(entry.chunks),
                "observation_id": entry.observation_id,
                "url": entry.url,
                "title": entry.title,
                "text": entry.chunks[idx],
            },
        }


def _select_field_aware_observation(
    text: str,
    *,
    max_chars: int,
    obs_buffer: ObservationBuffer | None,
    source_tool: str,
    observation_id: int | None,
    url: str = "",
    title: str = "",
) -> str:
    clean = redact_sensitive_text(text)
    if len(clean) <= max_chars:
        return clean

    lines = clean.splitlines()
    structural_headers: list[str] = []
    priority_fact_lines: list[str] = []
    viewport_control_lines: list[str] = []
    other_head_lines: list[str] = []
    tail_lines: list[str] = []

    seen: set[int] = set()
    generic_head_nav = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        is_offscreen = "[offscreen:" in stripped
        if stripped.startswith(("[PAGE]", "[VIEWPORT]", "[FOCUS]", "[MODAL]", "[RECOVERY]", "[HINT]", "[PREVIOUSLY_VISITED]", "<<<UNTRUSTED", "<<<END_UNTRUSTED")):
            structural_headers.append(line)
            seen.add(i)
        elif _HIGH_SIGNAL_LINE_RE.search(line) and not is_offscreen:
            # Prices, stock/totals, specs, headings, and errors in viewport are highest priority
            priority_fact_lines.append(line)
            seen.add(i)
        elif _REF_LINE_RE.match(line):
            # Prioritize interactive controls visible in viewport/searchboxes before repetitive top nav links
            if "[searchbox" in stripped or any(tag in stripped for tag in ("button ", "textbox ", "combobox ", "checkbox ")):
                priority_fact_lines.append(line)
            elif not is_offscreen:
                if i < 25 and generic_head_nav < 8:
                    other_head_lines.append(line)
                    generic_head_nav += 1
                else:
                    viewport_control_lines.append(line)
            elif i < 20 and generic_head_nav < 6:
                other_head_lines.append(line)
                generic_head_nav += 1
            seen.add(i)
        elif i < 25:
            other_head_lines.append(line)
            seen.add(i)

    # Preserve tail lines so items/results/errors near the bottom are never lost
    for i in range(max(0, len(lines) - 12), len(lines)):
        if i not in seen and lines[i].strip():
            tail_lines.append(lines[i])

    # Assemble bounded view preserving headers -> high-signal facts/prices -> viewport controls -> head -> tail
    selected: list[str] = []
    char_budget = max(800, max_chars - 240)
    used = 0

    def _push(line_list: list[str], budget_limit: int) -> None:
        nonlocal used
        for ln in line_list:
            ln_cost = len(ln) + 1
            if used + ln_cost > budget_limit:
                break
            selected.append(ln)
            used += ln_cost

    _push(structural_headers, int(char_budget * 0.28))
    _push(priority_fact_lines, int(char_budget * 0.68))
    _push(viewport_control_lines, int(char_budget * 0.85))
    _push(other_head_lines, int(char_budget * 0.92))
    _push(tail_lines, char_budget)

    body = "\n".join(selected).strip()
    if not body:
        # Fallback for single giant line without newlines
        half = max(300, char_budget // 2 - 20)
        body = clean[:half] + "\n...\n" + clean[-half:]

    if obs_buffer is not None:
        entry = obs_buffer.store(
            clean,
            source_tool=source_tool,
            observation_id=observation_id,
            url=url,
            title=title,
        )
        notice = (
            f"\n[OBSERVATION COMPACTED: buffer chunk_id='{entry.chunk_id}' "
            f"({len(entry.chunks)} chunks, {len(clean)} chars total). "
            f"Call {INTERNAL_CHUNK_TOOL_NAME}(chunk_id='{entry.chunk_id}', chunk_index=1) or pass query='...' to inspect omitted content.]"
        )
        return body + notice

    return body + f"\n... [compacted {len(clean)} chars -> {len(body)} chars keeping headers, refs, key facts & tail]"


def _bound_recursive_value(
    val: Any,
    *,
    key_name: str,
    max_str_chars: int,
    max_list_items: int,
    obs_buffer: ObservationBuffer | None,
    source_tool: str,
    observation_id: int | None,
    url: str,
    title: str,
    depth: int = 0,
) -> Any:
    if isinstance(val, str):
        if key_name in ("observation", "text", "content", "body", "html") or len(val) > max_str_chars:
            return _select_field_aware_observation(
                val,
                max_chars=max_str_chars,
                obs_buffer=obs_buffer if len(val) > max_str_chars else None,
                source_tool=source_tool,
                observation_id=observation_id,
                url=url,
                title=title,
            )
        return redact_sensitive_text(val)

    if isinstance(val, list):
        if depth >= 4:
            return f"[list:{len(val)} items]"
        bounded_items = [
            _bound_recursive_value(
                item,
                key_name=key_name,
                max_str_chars=max(600, max_str_chars // 2),
                max_list_items=max_list_items,
                obs_buffer=None,
                source_tool=source_tool,
                observation_id=observation_id,
                url=url,
                title=title,
                depth=depth + 1,
            )
            for item in val[:max_list_items]
        ]
        if len(val) > max_list_items:
            # Also keep the final item so totals/last results remain visible
            last_item = _bound_recursive_value(
                val[-1],
                key_name=key_name,
                max_str_chars=max(400, max_str_chars // 3),
                max_list_items=max_list_items,
                obs_buffer=None,
                source_tool=source_tool,
                observation_id=observation_id,
                url=url,
                title=title,
                depth=depth + 1,
            )
            bounded_items.append({"notice": f"... {len(val) - max_list_items - 1} middle items omitted"})
            bounded_items.append(last_item)
        return bounded_items

    if isinstance(val, dict):
        if depth >= 5:
            return {k: str(v)[:120] for k, v in list(val.items())[:8]}
        out: dict[str, Any] = {}
        for k, v in val.items():
            out[str(k)] = _bound_recursive_value(
                v,
                key_name=str(k),
                max_str_chars=max_str_chars,
                max_list_items=max_list_items,
                obs_buffer=obs_buffer,
                source_tool=source_tool,
                observation_id=observation_id,
                url=url,
                title=title,
                depth=depth + 1,
            )
        return out

    return val


def format_tool_result_for_llm(
    tool_call_result: Any,
    *,
    obs_buffer: ObservationBuffer | None = None,
    source_tool: str = "",
    max_obs_chars: int = AGENT_OBSERVATION_MAX_CHARS,
) -> str:
    """
    Field-aware tool output formatter that preserves page identity, refs, key facts,
    errors, and trailing context, redacts secrets, and buffers overflow into chunks.
    """
    if not isinstance(tool_call_result, dict):
        return _select_field_aware_observation(
            str(tool_call_result),
            max_chars=max_obs_chars,
            obs_buffer=obs_buffer,
            source_tool=source_tool,
            observation_id=None,
        )

    clean: dict[str, Any] = {}
    for key in ("success", "message", "error", "rtsi", "result", "terminate", "recoverable"):
        if key in tool_call_result and tool_call_result[key] is not None:
            clean[key] = tool_call_result[key]

    if not clean:
        clean = {"message": tool_call_result.get("message", "Action executed.")}

    result_obj = clean.get("result")
    obs_id = None
    url = ""
    title = ""
    if isinstance(result_obj, dict):
        obs_id = result_obj.get("observation_id")
        meta = result_obj.get("observation_meta") or result_obj.get("page") or {}
        if isinstance(meta, dict):
            url = str(meta.get("url") or "")
            title = str(meta.get("title") or "")
        url = url or str(result_obj.get("url") or "")
        title = title or str(result_obj.get("title") or "")
    elif isinstance(clean.get("rtsi"), dict):
        obs_id = clean["rtsi"].get("observation_id")

    for k in list(clean.keys()):
        if k == "rtsi" or k == "success" or k == "terminate" or k == "recoverable":
            continue
        clean[k] = _bound_recursive_value(
            clean[k],
            key_name=k,
            max_str_chars=max_obs_chars,
            max_list_items=20,
            obs_buffer=obs_buffer,
            source_tool=source_tool,
            observation_id=obs_id,
            url=url,
            title=title,
        )

    return json.dumps(clean, ensure_ascii=False)
