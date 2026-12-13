from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from bson import ObjectId

from src.core.configs import PATH_TO_QUINCE
from src.core.state import quince_db_memory
from src.schemas.ChatSchema import Message
from src.services.context.tiered_context import (
    scrub_credentials_for_memory,
    tiered_context,
)
from src.services.db.db import get_db
from src.services.db.memory.memory import DBMemory
from src.utils.utils import get_datetime

logger = logging.getLogger(__name__)

# Matches @memory, @note, @notes only at start or after whitespace/opening punctuation,
# so email addresses like user@gmail.com or example@note.com never trigger false positives.
_DIRECTIVE_TAG_RE = re.compile(
    r"(?:^|(?<=[\s(\[{\"'`]))@(notes?|memory)\b:?",
    re.IGNORECASE,
)

# Concrete literal tokens that must survive rewriting intact.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_DIGIT_GROUP_RE = re.compile(r"(?:\+?\d[\d\s().-]{2,}\d|\b\d{3,}\b)")

_THINK_BLOCK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL)

# Detects leftover first-person wording outside protected emails/URLs.
_FIRST_PERSON_CHECK_RE = re.compile(
    r"(?:\b(?:my|me|mine|myself|I'm|I've|I'll|I'd|i'm|i've|i'll|i'd|our|ours|ourselves)\b|(?<![A-Za-z0-9_.])\bI\b(?![A-Za-z0-9_.]))"
)

_META_PREFIX_PATTERNS = (
    re.compile(
        r"^(?:please\s+)?(?:do\s+|kindly\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
        r"(?:remember|save|store|keep|record|jot\s+down|write\s+down|add|put|make\s+a\s+note|take\s+a\s+note)"
        r"(?:\s+(?:this|that|to\s+memory|in\s+(?:your\s+)?(?:memory|notes?)|as\s+a\s+note))*"
        r"(?:\s+that)?\s*[:,-]?\s*",
        re.IGNORECASE,
    ),
)

_META_SUFFIX_PATTERNS = (
    re.compile(
        r"(?:\s*,?\s*and)?\s+(?:store|save|keep|put|remember)\s+(?:it|this|them)?\s*"
        r"(?:somewhere\s+)?(?:safe(?:ly)?\s+)?(?:in|into|to)\s+(?:your\s+)?(?:memory|notes?)?\s*(?=(?:[:;.\-]|$))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s+(?:somewhere\s+)?(?:safe(?:ly)?\s+)?in\s+your\s+(?:memory|notes?)\s*(?=(?:[:;.\-]|$))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s+(?:for\s+future\s+(?:sessions?|reference)|permanently)\b",
        re.IGNORECASE,
    ),
)

QUINCE_NOTES_DIR = PATH_TO_QUINCE / "quince_notes"
_app_db_memories: dict[str, DBMemory] = {"quince": quince_db_memory}

REWRITE_SYSTEM_PROMPT = """You convert a user's personal reminder/note command into a concise, accurate THIRD-PERSON factual record.

Strict rules:
1. Write ONLY in third person referring to "the user" (e.g., "The user's...", "The user prefers...", "Their...").
   NEVER use first person ("I", "my", "me", "mine", "myself") or second person ("you", "your").
2. Strip meta-commands like "Do remember", "store it somewhere safe", "take a note", "@memory", "@note".
3. Preserve EVERY concrete fact, email, phone number, date, time, URL, name, code, and number EXACTLY verbatim. Never alter, shorten, round, or invent any value.
4. Keep it concise, factual, and natural to read.
5. Set "has_other_request": true ONLY if the user clearly asked a separate unrelated question or requested another action (like searching the web or opening Chrome) IN ADDITION to saving the memory/note. Otherwise false.
6. Return ONLY valid JSON with keys:
   {"third_person": string, "note_title": string, "has_other_request": boolean, "other_request": string}"""


@dataclass(slots=True)
class DirectiveParseResult:
    targets: list[str]
    cleaned_text: str
    raw_text: str


@dataclass(slots=True)
class ThirdPersonRewriteResult:
    third_person_text: str
    note_title: str
    has_other_request: bool = False
    other_request: str = ""
    used_llm: bool = False


@dataclass(slots=True)
class DirectiveStorageOutcome:
    targets: list[str]
    stored_text: str
    note_title: str
    has_other_request: bool
    other_request: str
    memory_result: dict[str, Any] | None = None
    note_result: dict[str, Any] | None = None
    saved_events: list[dict[str, Any]] = field(default_factory=list)


def get_app_db_memory(application: str) -> DBMemory:
    if application == "quince":
        return quince_db_memory
    if application not in _app_db_memories:
        _app_db_memories[application] = DBMemory(db_name=application, application=application)
    return _app_db_memories[application]


def parse_storage_directives(text: str) -> DirectiveParseResult:
    """
    Deterministically detect explicit @note / @notes / @memory directives.
    Does not false-trigger on @ inside emails or URLs.
    """
    raw = str(text or "")
    if not raw.strip():
        return DirectiveParseResult(targets=[], cleaned_text="", raw_text=raw)

    targets: list[str] = []
    for match in _DIRECTIVE_TAG_RE.finditer(raw):
        tag = match.group(1).lower()
        canonical = "note" if tag in ("note", "notes") else "memory"
        if canonical not in targets:
            targets.append(canonical)

    if not targets:
        return DirectiveParseResult(targets=[], cleaned_text=raw.strip(), raw_text=raw)

    cleaned = _DIRECTIVE_TAG_RE.sub(" ", raw)
    # Collapse excess whitespace while preserving single newlines for structured multi-line notes
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"^[\s:,\-]+", "", cleaned).strip()

    return DirectiveParseResult(targets=targets, cleaned_text=cleaned, raw_text=raw)


def _protect_spans(text: str) -> tuple[str, dict[str, str]]:
    """Temporarily replace emails and URLs with placeholders so pronoun rules cannot touch them."""
    placeholders: dict[str, str] = {}

    def _sub(pattern: re.Pattern[str], source: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            key = f"__PROTECTED_TOKEN_{len(placeholders)}__"
            placeholders[key] = m.group(0)
            return key

        return pattern.sub(_repl, source)

    out = _sub(_URL_RE, text)
    out = _sub(_EMAIL_RE, out)
    return out, placeholders


def _restore_spans(text: str, placeholders: dict[str, str]) -> str:
    out = text
    for key, val in placeholders.items():
        out = out.replace(key, val)
    return out


def _apply_pronoun_rewrite(protected_text: str) -> str:
    """Convert 1st-person pronouns to 3rd-person on placeholder-protected text."""
    out = protected_text

    # Verb contractions / conjugated "I" forms first
    rules: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
        (re.compile(r"\bI(?:'m|\s+am)\b"), "the user is"),
        (re.compile(r"\bI(?:'ve|\s+have)\b"), "the user has"),
        (re.compile(r"\bI(?:'d|\s+would)\b"), "the user would"),
        (re.compile(r"\bI(?:'ll|\s+will)\b"), "the user will"),
        (re.compile(r"\b(?:I\s+was|was\s+I)\b"), lambda m: "the user was" if m.group(0).lower().startswith("i") else "was the user"),
        (re.compile(r"(?i)\bmy\b"), "the user's"),
        (re.compile(r"(?i)\bmine\b"), "the user's"),
        (re.compile(r"(?i)\bmyself\b"), "themselves"),
        (re.compile(r"(?i)\bwe(?:'re|\s+are)\b"), "the user is"),
        (re.compile(r"(?i)\bwe(?:'ve|\s+have)\b"), "the user has"),
        (re.compile(r"(?i)\bour\b"), "the user's"),
        (re.compile(r"(?i)\bourselves\b"), "themselves"),
        # Handle common present-tense 1st-person verbs ("I prefer/work/live/like/need/want/use/have/had/got")
        (
            re.compile(r"\bI\s+(prefer|work|live|like|love|hate|need|want|use|own|speak|study|teach|play|run|drive|take|eat|drink)\b"),
            lambda m: f"the user {m.group(1).lower()}s",
        ),
        (re.compile(r"\bI\s+(go|do)\b"), lambda m: f"the user {m.group(1).lower()}es"),
        (re.compile(r"\bI\b"), "the user"),
        (re.compile(r"(?i)\bme\b"), "the user"),
        (re.compile(r"(?i)\bus\b"), "the user"),
    )
    for pattern, repl in rules:
        out = pattern.sub(repl, out)
    return out


def _strip_meta_wrappers(text: str) -> str:
    out = text.strip()
    for _ in range(3):
        prev = out
        for pat in _META_PREFIX_PATTERNS:
            out = pat.sub("", out).strip()
        for pat in _META_SUFFIX_PATTERNS:
            out = pat.sub("", out).strip()
        if out == prev:
            break
    out = re.sub(r"\s+([,:;.!?])", r"\1", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    out = re.sub(r"^[,:\-;]+\s*", "", out).strip()
    return out


def deterministic_to_third_person(text: str) -> str:
    """
    Deterministically convert a reminder/note prompt into clean 3rd-person factual wording,
    stripping command wrappers while preserving emails, URLs, and numbers intact.
    """
    cleaned = _DIRECTIVE_TAG_RE.sub(" ", str(text or ""))
    protected, placeholders = _protect_spans(cleaned)
    stripped = _strip_meta_wrappers(protected)
    if not stripped:
        stripped = protected.strip()

    rewritten = _apply_pronoun_rewrite(stripped)
    rewritten = _restore_spans(rewritten, placeholders)
    rewritten = re.sub(r"\s{2,}", " ", rewritten).strip()

    # Capitalize start cleanly without altering URLs/emails/all-caps acronyms
    if rewritten and rewritten[0].islower() and not rewritten.startswith("http"):
        rewritten = rewritten[0].upper() + rewritten[1:]
    if rewritten and rewritten[-1] not in ".!?":
        rewritten += "."
    return rewritten


def _extract_literal_anchors(text: str) -> list[str]:
    """Extract emails, URLs, and normalized numeric groups that must not be lost during LLM rewrite."""
    anchors: list[str] = []
    for m in _EMAIL_RE.finditer(text):
        anchors.append(m.group(0).casefold())
    for m in _URL_RE.finditer(text):
        anchors.append(m.group(0).casefold())
    # Check digit-only sequences for phone numbers / IDs (>=3 consecutive or grouped digits)
    masked = _URL_RE.sub(" ", _EMAIL_RE.sub(" ", text))
    for m in _DIGIT_GROUP_RE.finditer(masked):
        digits = re.sub(r"\D", "", m.group(0))
        if len(digits) >= 3:
            anchors.append(digits)
    return anchors


def _preserves_anchors(source_text: str, candidate_text: str) -> bool:
    anchors = _extract_literal_anchors(source_text)
    if not anchors:
        return True
    cand_lower = candidate_text.casefold()
    cand_digits = re.sub(r"\D", "", candidate_text)
    for anchor in anchors:
        if "@" in anchor or anchor.startswith("http"):
            if anchor not in cand_lower:
                return False
        else:
            if anchor not in cand_digits:
                return False
    return True


def _has_first_person_pronouns(text: str) -> bool:
    protected, _ = _protect_spans(text)
    return bool(_FIRST_PERSON_CHECK_RE.search(protected))


def derive_note_title(third_person_text: str, *, fallback: str = "Saved Note") -> str:
    """Derive a concise filesystem-safe title from 3rd-person note text."""
    body = str(third_person_text or "").strip()
    body = re.sub(r"^(?:The user's|The user)\s+", "", body, flags=re.IGNORECASE)
    # Strip trailing email/phone payloads so the title summarizes the subject cleanly
    body = re.split(r"[:\n]", body, maxsplit=1)[0].strip()
    body = _EMAIL_RE.sub("", body)
    body = re.sub(r"[^A-Za-z0-9\s_-]+", " ", body)
    words = [w for w in body.split() if w][:6]
    if not words:
        return fallback
    title = " ".join(words).strip()
    # Preserve existing acronyms while titling lowercase words
    titled = " ".join(w if w.isupper() and len(w) > 1 else w.capitalize() for w in title.split())
    return titled[:64] or fallback


def _extract_llm_content(raw_response: Any) -> str:
    if isinstance(raw_response, dict):
        choices = raw_response.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            if isinstance(msg, dict):
                return str(msg.get("content") or "")
        return str(raw_response.get("content") or "")
    return str(raw_response or "")


def _parse_rewrite_payload(raw_text: str) -> dict[str, Any] | None:
    cleaned = _THINK_BLOCK_RE.sub("", raw_text or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict) and str(parsed.get("third_person") or "").strip():
                return parsed
        except Exception:
            pass
    # Plain-text response fallback if model ignored JSON instruction
    if not cleaned.startswith("{"):
        return {
            "third_person": cleaned.strip().strip('"'),
            "note_title": "",
            "has_other_request": False,
            "other_request": "",
        }
    return None


async def rewrite_to_third_person(
    cleaned_text: str,
    *,
    llm_call: Callable[[list[Message]], Awaitable[Any]] | None = None,
) -> ThirdPersonRewriteResult:
    """
    Convert directive content into concise 3rd-person text.
    Uses the active LLM (local or cloud via `llm_call`) when available,
    verified against concrete facts and 3rd-person rules, with deterministic fallback.
    """
    fallback_text = deterministic_to_third_person(cleaned_text)
    fallback_title = derive_note_title(fallback_text)

    if llm_call is None or not cleaned_text.strip():
        return ThirdPersonRewriteResult(
            third_person_text=fallback_text,
            note_title=fallback_title,
            used_llm=False,
        )

    try:
        messages = [
            Message(role="system", content=REWRITE_SYSTEM_PROMPT),
            Message(role="user", content=cleaned_text),
        ]
        raw_resp = await llm_call(messages)
        parsed = _parse_rewrite_payload(_extract_llm_content(raw_resp))
        if not parsed:
            return ThirdPersonRewriteResult(
                third_person_text=fallback_text,
                note_title=fallback_title,
                used_llm=False,
            )

        candidate = str(parsed.get("third_person") or "").strip()
        if _has_first_person_pronouns(candidate):
            candidate = deterministic_to_third_person(candidate)

        if not candidate or not _preserves_anchors(cleaned_text, candidate):
            logger.warning(
                "LLM 3rd-person rewrite dropped literal facts or returned empty; using deterministic rewrite."
            )
            return ThirdPersonRewriteResult(
                third_person_text=fallback_text,
                note_title=fallback_title,
                used_llm=False,
            )

        raw_title = str(parsed.get("note_title") or "").strip()
        if not raw_title or raw_title.casefold() in {"note", "untitled", "saved note", "memory"}:
            note_title = derive_note_title(candidate)
        else:
            note_title = re.sub(r'[<>:"/\\|?*]', "_", raw_title).strip()[:64] or derive_note_title(candidate)

        has_other = bool(parsed.get("has_other_request", False))
        other_req = str(parsed.get("other_request") or "").strip() if has_other else ""
        if has_other and not other_req:
            has_other = False

        return ThirdPersonRewriteResult(
            third_person_text=candidate,
            note_title=note_title,
            has_other_request=has_other,
            other_request=other_req,
            used_llm=True,
        )
    except Exception as exc:
        logger.warning("3rd-person LLM rewrite failed (%s); falling back to deterministic converter.", exc)
        return ThirdPersonRewriteResult(
            third_person_text=fallback_text,
            note_title=fallback_title,
            used_llm=False,
        )


def _write_quince_markdown_note(title: str, content: str, *, notes_dir: Path | None = None) -> str | None:
    """Persist a matching Markdown file in quince_notes/ so Quince MCP note tools also see it."""
    target_dir = notes_dir or QUINCE_NOTES_DIR
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_stem = re.sub(r'[<>:"/\\|?*]', "_", title).strip().rstrip(".") or "Saved Note"
        candidate = target_dir / f"{safe_stem}.md"
        counter = 2
        while candidate.exists():
            candidate = target_dir / f"{safe_stem} ({counter}).md"
            counter += 1
        candidate.write_text(content, encoding="utf-8", newline="")
        return str(candidate)
    except Exception as exc:
        logger.warning("Could not write quince markdown note file: %s", exc)
        return None


async def save_directive_targets(
    *,
    application: str,
    targets: list[str],
    third_person_text: str,
    note_title: str,
    notes_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """
    Deterministically store sanitized 3rd-person text in the requested targets:
      - 'memory': MongoDB <application>.memory (persistent across sessions)
      - 'note': MongoDB <application>.notes + TieredContext persistent Chroma/BM25 index
                + (for quince) local Markdown note in quince_notes/
    """
    safe_text = scrub_credentials_for_memory(third_person_text).strip()
    safe_title = scrub_credentials_for_memory(note_title).strip() or "Saved Note"
    if not safe_text:
        raise ValueError("Nothing non-empty remained after sanitization to store.")

    memory_res: dict[str, Any] | None = None
    note_res: dict[str, Any] | None = None

    if "memory" in targets:
        db_mem = get_app_db_memory(application)
        added = await db_mem.add_one(memory=safe_text, is_temporary=False)
        memory_res = {
            "memory_id": added.get("memory_id"),
            "memory_number": added.get("memory_number"),
            "content": safe_text,
            "is_temporary": False,
        }

    if "note" in targets:
        now = get_datetime()
        note_id = str(ObjectId())
        try:
            db = get_db(application)
            insert_doc = {
                "_id": ObjectId(note_id),
                "application": application,
                "title": safe_title,
                "content": safe_text,
                "created_at": now,
                "updated_at": now,
                "metadata": {"source": "directive", "perspective": "third_person"},
            }
            db["notes"].insert_one(insert_doc)
        except Exception as exc:
            logger.warning("Failed to insert note into %s.notes MongoDB collection: %s", application, exc)

        chunks_indexed = 0
        try:
            chunks_indexed = tiered_context.upsert_note(
                application=application,
                note_id=note_id,
                title=safe_title,
                content=safe_text,
                metadata={"source": "directive", "perspective": "third_person"},
            )
        except Exception as exc:
            logger.warning("Failed to index note into persistent stores for %s: %s", application, exc)

        file_path = None
        if application == "quince":
            file_path = _write_quince_markdown_note(safe_title, safe_text, notes_dir=notes_dir)

        note_res = {
            "note_id": note_id,
            "title": safe_title,
            "content": safe_text,
            "chunks_indexed": chunks_indexed,
            "file_path": file_path,
        }

    return memory_res, note_res


async def process_storage_directives(
    *,
    user_text: str,
    application: str,
    llm_call: Callable[[list[Message]], Awaitable[Any]] | None = None,
    notes_dir: Path | None = None,
) -> DirectiveStorageOutcome | None:
    """
    Detect @note / @memory directives in user_text, convert the content to 3rd person,
    and deterministically persist into the target stores. Returns None if no directive found.
    """
    parsed = parse_storage_directives(user_text)
    if not parsed.targets:
        return None

    source_text = parsed.cleaned_text or parsed.raw_text
    rewritten = await rewrite_to_third_person(source_text, llm_call=llm_call)
    safe_entry = scrub_credentials_for_memory(rewritten.third_person_text).strip()

    memory_res, note_res = await save_directive_targets(
        application=application,
        targets=parsed.targets,
        third_person_text=safe_entry,
        note_title=rewritten.note_title,
        notes_dir=notes_dir,
    )

    events: list[dict[str, Any]] = []
    if memory_res is not None:
        events.append({"type": "memory.saved", "data": memory_res})
    if note_res is not None:
        events.append({"type": "note.saved", "data": note_res})

    return DirectiveStorageOutcome(
        targets=parsed.targets,
        stored_text=memory_res["content"] if memory_res else note_res["content"],
        note_title=rewritten.note_title,
        has_other_request=rewritten.has_other_request,
        other_request=rewritten.other_request,
        memory_result=memory_res,
        note_result=note_res,
        saved_events=events,
    )


def format_directive_confirmation(outcome: DirectiveStorageOutcome) -> str:
    """Build a concise user-facing confirmation showing the exact 3rd-person entry stored."""
    if outcome.memory_result and outcome.note_result:
        header = f'Saved to memory and note ("{outcome.note_title}"):'
    elif outcome.memory_result:
        header = "Saved to memory:"
    else:
        header = f'Saved to note ("{outcome.note_title}"):'
    return f"{header}\n{outcome.stored_text}"
