from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Awaitable, Callable, NoReturn, Optional, TypeVar

from fastapi import HTTPException, Response
from fastapi.responses import StreamingResponse
from google import genai
from google.genai import errors, types

from src.core.configs import (
    GEMINI_MODEL_NAME,
    LLM_ROOT_SYSTEM_PROMPT,
    get_gemini_api_keys,
)
from src.schemas.ChatSchema import ChatRequest

logger = logging.getLogger(__name__)

T = TypeVar("T")

_RETRY_DELAY_RE = re.compile(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", re.IGNORECASE)
_HTTP_OPTIONS = types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1))
_ALLOWED_SCHEMA_KEYS = {
    "type",
    "description",
    "enum",
    "properties",
    "required",
    "items",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "nullable",
    "anyOf",
}


def _extract_retry_delay_seconds(exc: Exception, default: float, max_seconds: float = 3600.0) -> float:
    """Parse upstream RetryInfo retryDelay or Retry-After header if present, bounded to max_seconds."""
    headers = getattr(exc, "headers", None) or {}
    if isinstance(headers, dict):
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(default, min(max_seconds, float(retry_after)))
            except (TypeError, ValueError):
                pass

    text = str(exc or "")
    cause = getattr(exc, "__cause__", None)
    if cause:
        text = f"{text} {cause}"
    match = _RETRY_DELAY_RE.search(text)
    if not match:
        return default
    try:
        parsed = float(match.group(1))
        return max(default, min(max_seconds, parsed))
    except ValueError:
        return default


class CircularKeyManager:
    """Thread-safe circular API key manager with per-key cooldown and circuit-breaker failover."""

    def __init__(
        self,
        *,
        provider_name: str,
        keys_getter: Callable[[], list[str]],
        env_var_hint: str,
        default_cooldown_429: float = 30.0,
        default_cooldown_503: float = 15.0,
    ):
        self._provider_name = provider_name
        self._keys_getter = keys_getter
        self._env_var_hint = env_var_hint
        self._lock = threading.Lock()
        self._current_index: int = 0
        self._key_cooldowns: dict[str, float] = {}
        self._cooldown_429 = default_cooldown_429
        self._cooldown_503 = default_cooldown_503

    def get_keys(self) -> list[str]:
        return [k for k in self._keys_getter() if k and k.strip()]

    @staticmethod
    def mask_key(key: str) -> str:
        s = key.strip()
        if len(s) <= 8:
            return s[:2] + "***" + s[-2:] if len(s) >= 4 else "***"
        return f"{s[:4]}...{s[-4:]}"

    def get_active_key(self) -> str:
        with self._lock:
            keys = self.get_keys()
            if not keys:
                raise RuntimeError(
                    f"No {self._provider_name} API keys configured. Set {self._env_var_hint} in .env."
                )

            now = time.time()
            total = len(keys)
            curr_key = keys[self._current_index % total]
            if curr_key not in self._key_cooldowns or now >= self._key_cooldowns[curr_key]:
                return curr_key

            for offset in range(1, total):
                cand_idx = (self._current_index + offset) % total
                cand_key = keys[cand_idx]
                if cand_key not in self._key_cooldowns or now >= self._key_cooldowns[cand_key]:
                    self._current_index = cand_idx
                    logger.info(
                        "Rotated to healthy %s API key (index %d/%d, %s)",
                        self._provider_name,
                        cand_idx + 1,
                        total,
                        self.mask_key(cand_key),
                    )
                    return cand_key

            earliest_idx = self._current_index % total
            earliest_time = self._key_cooldowns.get(keys[earliest_idx], float("inf"))
            for idx, k in enumerate(keys):
                exp = self._key_cooldowns.get(k, float("inf"))
                if exp < earliest_time:
                    earliest_time = exp
                    earliest_idx = idx
            self._current_index = earliest_idx
            return keys[self._current_index]

    def switch_to_next_key(
        self,
        failed_key: str | None = None,
        reason: str = "",
        cooldown_seconds: float | None = None,
    ) -> str:
        with self._lock:
            keys = self.get_keys()
            if not keys:
                raise RuntimeError(f"No {self._provider_name} API keys configured.")

            total = len(keys)
            now = time.time()
            cooldown = cooldown_seconds if cooldown_seconds is not None else self._cooldown_429
            if failed_key:
                self._key_cooldowns[failed_key] = now + cooldown

            prev_idx = self._current_index
            self._current_index = (self._current_index + 1) % total
            next_key = keys[self._current_index]

            logger.warning(
                "Circularly switched %s API key from index %d (%s) to index %d (%s) [Total: %d keys] due to: %s. Cooldown: %0.0fs",
                self._provider_name,
                prev_idx + 1,
                self.mask_key(failed_key or keys[prev_idx % total]),
                self._current_index + 1,
                self.mask_key(next_key),
                total,
                reason or "rate limit / service error",
                cooldown,
            )
            return next_key

    def mark_key_healthy(self, key: str) -> None:
        with self._lock:
            self._key_cooldowns.pop(key, None)

    def check_all_in_cooldown(self) -> tuple[bool, int]:
        with self._lock:
            keys = self.get_keys()
            if not keys:
                return False, 0
            now = time.time()
            remaining: list[int] = []
            for k in keys:
                exp = self._key_cooldowns.get(k, 0)
                if exp > now:
                    remaining.append(int(exp - now) + 1)
                else:
                    return False, 0
            return True, min(remaining) if remaining else int(self._cooldown_429)

    def _classify_failure(self, exc: Exception) -> tuple[bool, float, str]:
        if isinstance(exc, HTTPException):
            if exc.status_code in (401, 403, 429, 500, 502, 503, 504):
                if exc.status_code in (401, 403):
                    return True, 300.0, f"invalid or unauthorized API key (HTTP {exc.status_code})"
                if exc.status_code == 429:
                    cooldown = _extract_retry_delay_seconds(exc, self._cooldown_429)
                    return True, cooldown, "rate limit / quota exceeded (HTTP 429)"
                return True, self._cooldown_503, f"upstream service error / timeout (HTTP {exc.status_code})"
            return False, 0.0, ""

        err_msg = str(exc).lower()
        if any(w in err_msg for w in ("api_key", "api key", "unauthorized", "permission_denied", "forbidden", "invalid_api_key")):
            return True, 300.0, "invalid or unauthorized API key"
        if any(w in err_msg for w in ("429", "resource_exhausted", "quota", "rate", "too many requests")):
            return True, _extract_retry_delay_seconds(exc, self._cooldown_429), "quota exceeded"
        if any(w in err_msg for w in ("503", "502", "504", "unavailable", "overloaded", "timeout", "timed out", "connect", "connection", "network", "reset")):
            return True, self._cooldown_503, "service unavailable / timeout"
        return False, 0.0, ""

    def _prepare_cycle(self) -> list[str]:
        keys = self.get_keys()
        if not keys:
            raise HTTPException(
                status_code=503,
                detail=f"No {self._provider_name} API keys configured in {self._env_var_hint}.",
            )

        all_cooling, wait_sec = self.check_all_in_cooldown()
        if all_cooling:
            raise HTTPException(
                status_code=429,
                detail="All Gemini API keys are currently rate-limited. Please try again shortly.",
                headers={"Retry-After": str(wait_sec)},
            )
        return keys

    def _next_untried_key(self, keys: list[str], tried_keys: set[str]) -> str | None:
        active_key = self.get_active_key()
        if active_key in tried_keys:
            untried = [k for k in keys if k not in tried_keys]
            if not untried:
                return None
            active_key = untried[0]
        tried_keys.add(active_key)
        return active_key

    def _raise_exhausted(self, total_keys: int, last_exc: Exception | None) -> NoReturn:
        if last_exc:
            status_code = getattr(last_exc, "status_code", 429)
            logger.error(
                "All %d configured %s API keys failed during request cycle. Last error: %s",
                total_keys,
                self._provider_name,
                last_exc,
            )
            if status_code in (400, 401, 403):
                raise HTTPException(
                    status_code=502,
                    detail="Gemini API key rejected. Check GEMINI_API_KEYS in Basket/.env.",
                ) from last_exc
            if status_code == 429:
                headers = getattr(last_exc, "headers", None) or {"Retry-After": str(int(self._cooldown_429))}
                raise HTTPException(
                    status_code=429,
                    detail="Gemini API quota exhausted across configured keys.",
                    headers=headers,
                ) from last_exc
            headers = getattr(last_exc, "headers", None) or {"Retry-After": str(int(self._cooldown_503))}
            raise HTTPException(
                status_code=503,
                detail="Gemini API temporarily unavailable.",
                headers=headers,
            ) from last_exc

        raise HTTPException(
            status_code=503,
            detail="Gemini API temporarily unavailable.",
            headers={"Retry-After": str(int(self._cooldown_503))},
        )

    async def execute_with_circular_retry(self, call_fn: Callable[[str], Awaitable[T]]) -> T:
        keys = self._prepare_cycle()
        total_keys = len(keys)
        last_exc: Exception | None = None
        tried_keys: set[str] = set()

        for _ in range(total_keys):
            active_key = self._next_untried_key(keys, tried_keys)
            if active_key is None:
                break
            try:
                result = await call_fn(active_key)
                self.mark_key_healthy(active_key)
                return result
            except Exception as exc:
                should_rotate, cooldown, reason = self._classify_failure(exc)
                if not should_rotate:
                    raise
                self.switch_to_next_key(failed_key=active_key, reason=reason, cooldown_seconds=cooldown)
                last_exc = exc

        self._raise_exhausted(total_keys, last_exc)

    def status(self) -> dict[str, Any]:
        with self._lock:
            keys = self.get_keys()
            now = time.time()
            return {
                "provider": self._provider_name.lower(),
                "model": GEMINI_MODEL_NAME,
                "total_keys": len(keys),
                "active_index": self._current_index % max(1, len(keys)),
                "keys": [
                    {
                        "index": idx,
                        "key": self.mask_key(k),
                        "status": "cooldown" if self._key_cooldowns.get(k, 0) > now else "healthy",
                        "cooldown_remaining_seconds": max(0, int(self._key_cooldowns.get(k, 0) - now)),
                    }
                    for idx, k in enumerate(keys)
                ],
            }


gemini_key_manager = CircularKeyManager(
    provider_name="Gemini",
    keys_getter=get_gemini_api_keys,
    env_var_hint="GEMINI_API_KEYS",
)

_clients_lock = threading.Lock()
_cached_clients: dict[str, genai.Client] = {}

# Cache raw model Content objects (which carry thought_signature required by Gemini 2.5/3.x)
# keyed by synthetic tool call id.
_thought_cache_lock = threading.Lock()
_thought_content_cache: OrderedDict[str, types.Content] = OrderedDict()
_THOUGHT_CACHE_MAX = 256


def _cache_thought_content(call_id: str, content: types.Content | None) -> None:
    if not call_id or content is None:
        return
    with _thought_cache_lock:
        _thought_content_cache[call_id] = content
        _thought_content_cache.move_to_end(call_id)
        while len(_thought_content_cache) > _THOUGHT_CACHE_MAX:
            _thought_content_cache.popitem(last=False)


def _get_cached_thought_content(call_id: str) -> types.Content | None:
    with _thought_cache_lock:
        return _thought_content_cache.get(call_id)


def _get_client(api_key: str) -> genai.Client:
    with _clients_lock:
        client = _cached_clients.get(api_key)
        if client is None:
            client = genai.Client(api_key=api_key, http_options=_HTTP_OPTIONS)
            _cached_clients[api_key] = client
        return client


async def close_gemini_clients() -> None:
    """Close all cached Gemini clients cleanly on application shutdown."""
    with _clients_lock:
        clients = list(_cached_clients.values())
        _cached_clients.clear()
    for client in clients:
        try:
            aio = getattr(client, "aio", None)
            if aio is not None and hasattr(aio, "aclose"):
                await aio.aclose()
            elif hasattr(client, "close"):
                client.close()
        except Exception:
            pass


def _resolve_gemini_model(requested_model: Optional[str]) -> str:
    candidate = (requested_model or "").strip()
    if candidate.startswith("models/gemini"):
        candidate = candidate[len("models/") :]
    if candidate.startswith("gemini"):
        return candidate
    return GEMINI_MODEL_NAME


def _raise_mapped_gemini_error(exc: Exception) -> NoReturn:
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, errors.APIError):
        code = int(getattr(exc, "code", 500) or 500)
        msg = str(exc).lower()
        logger.warning("Gemini API error code=%s: %s", code, exc)
        if code == 429 or any(w in msg for w in ("resource_exhausted", "quota", "rate")):
            raise HTTPException(
                status_code=429,
                detail=str(exc),
                headers={"Retry-After": "30"},
            ) from exc
        if code in (401, 403) or any(
            w in msg for w in ("api_key", "api key", "permission", "credential", "unauthorized", "consumer_invalid")
        ):
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        if code in (500, 502, 503, 504) or any(w in msg for w in ("unavailable", "overloaded")):
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"Retry-After": "15"},
            ) from exc
        raise HTTPException(status_code=code if 400 <= code < 600 else 502, detail=str(exc)) from exc

    msg = str(exc).lower()
    if any(w in msg for w in ("429", "resource_exhausted", "quota", "rate")):
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": "30"}) from exc
    if any(w in msg for w in ("api_key", "api key", "permission", "credential", "unauthorized")):
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if any(w in msg for w in ("503", "unavailable", "overloaded", "timed out", "timeout", "connect", "connection", "reset", "network")):
        raise HTTPException(status_code=503, detail=str(exc), headers={"Retry-After": "15"}) from exc
    raise exc


def _sanitize_json_schema(schema: Any) -> dict[str, Any]:
    """Normalize OpenAI/JSON-Schema dict into Gemini-compatible parameters_json_schema."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    cleaned: dict[str, Any] = {}
    for key, val in schema.items():
        if key not in _ALLOWED_SCHEMA_KEYS:
            continue
        if key == "type":
            if isinstance(val, list):
                non_null = [t for t in val if t != "null"]
                cleaned["type"] = non_null[0] if non_null else "string"
                if "null" in val:
                    cleaned["nullable"] = True
            else:
                cleaned["type"] = val
        elif key == "properties" and isinstance(val, dict):
            cleaned["properties"] = {
                str(p_name): _sanitize_json_schema(p_schema)
                for p_name, p_schema in val.items()
            }
        elif key == "items":
            cleaned["items"] = _sanitize_json_schema(val)
        elif key == "anyOf" and isinstance(val, list):
            cleaned["anyOf"] = [_sanitize_json_schema(sub) for sub in val]
        else:
            cleaned[key] = val

    if "type" not in cleaned and "anyOf" not in cleaned:
        cleaned["type"] = "object" if "properties" in cleaned else "string"
    return cleaned


def _build_function_declarations(tools: list[dict[str, Any]]) -> tuple[list[types.FunctionDeclaration], list[str]]:
    declarations: list[types.FunctionDeclaration] = []
    names: list[str] = []
    for tool in tools:
        fn = tool.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        desc = str(fn.get("description") or "").strip()
        params = _sanitize_json_schema(fn.get("parameters") or {"type": "object", "properties": {}})
        declarations.append(
            types.FunctionDeclaration(
                name=name,
                description=desc or name,
                parameters_json_schema=params,
            )
        )
        names.append(name)
    return declarations, names


def _parse_json_or_text(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        return {"result": parsed}
    except Exception:
        return {"result": text}


def _convert_messages_to_gemini(request: ChatRequest) -> tuple[str | None, list[types.Content]]:
    """Convert Basket ChatRequest messages into (system_instruction, Gemini contents)."""
    system_parts: list[str] = []
    if LLM_ROOT_SYSTEM_PROMPT:
        system_parts.append(LLM_ROOT_SYSTEM_PROMPT)
    if request.system_prompt:
        system_parts.append(str(request.system_prompt))

    pending_call_names: dict[str, str] = {}
    contents: list[types.Content] = []
    consumed_cached_call_ids: set[str] = set()

    def _append_content(role: str, parts: list[types.Part]) -> None:
        if not parts:
            return
        if contents and contents[-1].role == role and not any(getattr(p, "function_call", None) for p in contents[-1].parts or []):
            contents[-1].parts = list(contents[-1].parts or []) + parts
        else:
            contents.append(types.Content(role=role, parts=parts))

    for message in request.messages:
        if message.role == "system":
            if str(message.content or "").strip():
                system_parts.append(str(message.content))
            continue

        if message.role == "assistant":
            tool_calls = message.tool_calls or []
            if tool_calls:
                used_cached = False
                for call in tool_calls:
                    cid = str(call.get("id") or "")
                    fn = call.get("function") or {}
                    fname = str(fn.get("name") or "")
                    if cid and fname:
                        pending_call_names[cid] = fname
                    cached = _get_cached_thought_content(cid)
                    if cached is not None:
                        contents.append(cached)
                        consumed_cached_call_ids.add(cid)
                        used_cached = True
                if not used_cached:
                    summaries = []
                    for call in tool_calls:
                        fn = call.get("function") or {}
                        summaries.append(f"Called tool `{fn.get('name', 'unknown')}` with arguments {fn.get('arguments', '{}')}")
                    _append_content("model", [types.Part.from_text(text="\n".join(summaries))])
                continue

            text = str(message.content or "")
            if text:
                _append_content("model", [types.Part.from_text(text=text)])
            continue

        if message.role == "tool":
            cid = str(message.tool_call_id or "")
            fname = pending_call_names.get(cid, "tool")
            payload = _parse_json_or_text(message.content)
            if cid in consumed_cached_call_ids:
                _append_content("user", [types.Part.from_function_response(name=fname, response=payload)])
            else:
                _append_content(
                    "user",
                    [types.Part.from_text(text=f"Tool `{fname}` result:\n{json.dumps(payload, ensure_ascii=False)}")],
                )
            continue

        # Normal user message
        text = str(message.content or "")
        if text:
            _append_content("user", [types.Part.from_text(text=text)])

    if not contents:
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text="Proceed.")]))

    if request.extra_images:
        image_parts: list[types.Part] = []
        for img in request.extra_images[:2]:
            b64 = str(img.get("data_base64") or "").strip()
            if not b64:
                continue
            try:
                raw_bytes = base64.b64decode(b64)
            except Exception:
                continue
            mime = str(img.get("mime_type") or "image/jpeg")
            image_parts.append(types.Part.from_bytes(data=raw_bytes, mime_type=mime))
        if image_parts:
            image_parts.append(
                types.Part.from_text(text="[Visual screenshot attached for current screen grounding]")
            )
            _append_content("user", image_parts)

    system_instruction = "\n\n".join(p.strip() for p in system_parts if p and p.strip()) or None
    return system_instruction, contents


def _build_generate_config(
    request: ChatRequest,
    system_instruction: str | None,
) -> tuple[types.GenerateContentConfig, list[str]]:
    tool_names: list[str] = []
    tools_cfg: list[types.Tool] | None = None
    tool_cfg: types.ToolConfig | None = None
    response_mime: str | None = None
    response_json_schema: dict[str, Any] | None = None

    if request.tools:
        declarations, tool_names = _build_function_declarations(request.tools)
        if declarations:
            tools_cfg = [types.Tool(function_declarations=declarations)]
            mode = "ANY" if (request.is_tool_call_request or request.tool_choice == "required") else (
                "NONE" if request.tool_choice == "none" else "AUTO"
            )
            fc_kwargs: dict[str, Any] = {"mode": mode}
            if mode == "ANY" and tool_names:
                fc_kwargs["allowed_function_names"] = tool_names
            tool_cfg = types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(**fc_kwargs)
            )

    if request.grammar is not None and not tools_cfg:
        raw_grammar = request.grammar.strip()
        if raw_grammar.startswith("{"):
            try:
                parsed = json.loads(raw_grammar)
                if isinstance(parsed, dict):
                    response_mime = "application/json"
                    response_json_schema = parsed
            except Exception:
                pass
        if response_json_schema is None and raw_grammar:
            grammar_note = (
                "Follow this output grammar strictly and return only valid matching output:\n"
                f"{raw_grammar}"
            )
            system_instruction = f"{system_instruction}\n\n{grammar_note}" if system_instruction else grammar_note

    stop_sequences: list[str] | None = None
    if isinstance(request.stop, str) and request.stop:
        stop_sequences = [request.stop]
    elif isinstance(request.stop, list):
        stop_sequences = [str(s) for s in request.stop if s is not None] or None

    thinking_cfg = None
    thinking_cls = getattr(types, "ThinkingConfig", None)
    # Only attach ThinkingConfig when thinking is explicitly requested; passing thinking_budget=0
    # causes 400 INVALID_ARGUMENT on thinking-enabled models such as gemini-3.5-flash-lite.
    if (
        thinking_cls is not None
        and bool(getattr(request, "thinking", False))
        and not (tools_cfg and (request.is_tool_call_request or request.tool_choice == "required"))
    ):
        try:
            thinking_cfg = thinking_cls(thinking_budget=-1)
        except Exception:
            thinking_cfg = None

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=tools_cfg,
        tool_config=tool_cfg,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.0 if (tools_cfg and (request.is_tool_call_request or request.tool_choice == "required")) else request.temperature,
        top_p=request.top_p,
        max_output_tokens=request.max_tokens,
        stop_sequences=stop_sequences,
        seed=request.seed,
        response_mime_type=response_mime,
        response_json_schema=response_json_schema,
        **({"thinking_config": thinking_cfg} if thinking_cfg is not None else {}),
    )
    return config, tool_names


def _extract_visible_text(response: Any) -> str:
    candidates = getattr(response, "candidates", None) or []
    if candidates:
        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or []
        chunks = [
            str(part.text)
            for part in parts
            if not getattr(part, "thought", False) and getattr(part, "text", None)
        ]
        if chunks:
            return "".join(chunks)
    text = getattr(response, "text", None)
    return str(text or "")


async def gemini_chat_completion_non_streaming(request: ChatRequest):
    model = _resolve_gemini_model(request.model)
    system_instruction, contents = _convert_messages_to_gemini(request)
    config, _ = _build_generate_config(request, system_instruction)

    async def _invoke(api_key: str):
        client = _get_client(api_key)
        try:
            return await client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=config,
            )
        except Exception as exc:
            _raise_mapped_gemini_error(exc)

    response = await gemini_key_manager.execute_with_circular_retry(_invoke)

    calls = list(getattr(response, "function_calls", None) or [])
    if request.abstract_tool_use:
        if not calls:
            visible = _extract_visible_text(response)
            logger.warning("Gemini returned no tool call. text=%r", visible)
            return None
        call = calls[0]
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        candidates = getattr(response, "candidates", None) or []
        cand_content = getattr(candidates[0], "content", None) if candidates else None
        _cache_thought_content(call_id, cand_content)
        args = dict(getattr(call, "args", None) or {})
        return {
            "id": call_id,
            "name": str(getattr(call, "name", "") or ""),
            "arguments": json.dumps(args, ensure_ascii=False),
        }

    text = _extract_visible_text(response).strip() if request.abstracted else _extract_visible_text(response)
    if request.abstracted:
        return text

    tool_calls_out = []
    candidates = getattr(response, "candidates", None) or []
    cand_content = getattr(candidates[0], "content", None) if candidates else None
    for call in calls:
        cid = f"call_{uuid.uuid4().hex[:12]}"
        _cache_thought_content(cid, cand_content)
        tool_calls_out.append(
            {
                "id": cid,
                "type": "function",
                "function": {
                    "name": str(getattr(call, "name", "") or ""),
                    "arguments": json.dumps(dict(getattr(call, "args", None) or {}), ensure_ascii=False),
                },
            }
        )

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": text,
                    **({"tool_calls": tool_calls_out} if tool_calls_out else {}),
                },
                "finish_reason": "tool_calls" if tool_calls_out else "stop",
            }
        ],
    }


async def gemini_chat_completion_streaming(
    request: ChatRequest,
    application: Optional[str] = None,
    request_id: Optional[str] = None,
) -> StreamingResponse:
    model = _resolve_gemini_model(request.model)
    system_instruction, contents = _convert_messages_to_gemini(request)
    config, _ = _build_generate_config(request, system_instruction)

    # Acquire initial stream under circular key rotation so quota/auth failures switch keys cleanly.
    async def _open_stream(api_key: str):
        client = _get_client(api_key)
        try:
            return await client.aio.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config,
            )
        except Exception as exc:
            _raise_mapped_gemini_error(exc)

    stream_iter = await gemini_key_manager.execute_with_circular_retry(_open_stream)

    async def event_generator():
        try:
            async for chunk in stream_iter:
                text = _extract_visible_text(chunk)
                if text:
                    yield text
        except Exception as exc:
            _raise_mapped_gemini_error(exc)
        finally:
            aclose = getattr(stream_iter, "aclose", None)
            if callable(aclose):
                try:
                    await aclose()
                except Exception:
                    pass

    req_id = request_id or str(uuid.uuid4())
    stream_headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "X-Request-ID": req_id,
    }
    if application:
        stream_headers["X-Basket-Application"] = application

    return StreamingResponse(
        event_generator(),
        media_type="text/plain",
        headers=stream_headers,
    )
