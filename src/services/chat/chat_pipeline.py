from __future__ import annotations
import asyncio
import io
import logging
import re
import sys
import time
import wave
import json
from dataclasses import dataclass
from typing import AsyncIterable, AsyncIterator, Any, Awaitable, Callable
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.datastructures import Headers, UploadFile

from src.clients.llama_stt import _transcribe
from src.clients.llama_llm import _chat_completion_streaming, _chat_completion_non_streaming
from src.clients.gemini_llm import (
    gemini_chat_completion_non_streaming,
    gemini_chat_completion_streaming,
)
from src.clients.pocket_tts import stream_tts_pcm
from src.schemas.ChatSchema import ChatRequest, Message
from src.services.session.session import append_chat_to_memory, _get_db_chats
from src.services.retrieval.chat_retriever import retrieve, _get_commands
from src.core.configs import (
    MCP_TOOL_CALL_LIMIT,
    AGENT_MAX_TOKENS,
    AGENT_REPEAT_PENALTY,
    AGENT_RETRY_MAX_TOKENS,
    AGENT_RETRY_REPEAT_PENALTY,
    AGENT_MAX_BROWSER_ACTIONS,
    AGENT_MAX_MODEL_CALLS,
    AGENT_MAX_MODEL_CALLS_CEILING,
    AGENT_MAX_DURATION_S,
    AGENT_RESERVED_VERIFICATION_CALLS,
    AGENT_CONTEXT_CHAR_BUDGET,
    AGENT_CLOUD_CONTEXT_CHAR_BUDGET,
)
from src.core.state import quince_chats
from src.utils.utils import get_datetime
from src.clients.quince_mcp import quince_mcp
from src.schemas.QuinceMCPTool import extract_rtsi_metadata
from src.services.context.tiered_context import tiered_context
from src.services.chat.observation_manager import (
    INTERNAL_CHUNK_TOOL_NAME,
    INTERNAL_CHUNK_TOOL_SCHEMA,
    ObservationBuffer,
    format_tool_result_for_llm,
)
from src.services.chat.task_ledger import TaskLedger
from src.services.chat.task_planner import create_task_plan
from src.services.chat.execution_state import ExecutionState, save_execution_checkpoint
from src.services.chat.execution_trace import ExecutionTraceRecorder
from src.services.chat.model_router import resolve_role_allocation
from src.services.chat.directive_storage import (
    format_directive_confirmation,
    get_app_db_memory,
    process_storage_directives,
)
from src.services.security.approval_gateway import get_approval_gateway
from src.services.google.oauth_service import get_google_oauth_manager
from src.services.google.workspace_mcp import (
    get_google_workspace_mcp,
    parse_google_tool_id,
)

logger = logging.getLogger(__name__)

# TODO: Decompose this spaghetti code
# TODO: Sanitize system prompts and send only right messages when tool calling

REALTIME_TTS_SAMPLE_RATE = 24_000
REALTIME_TTS_CHANNELS = 1
REALTIME_TTS_SAMPLE_WIDTH = 2

@dataclass(slots=True)
class VoicePipelineConfig:
    application: str = "quince"
    chat_id: str | None = None
    retrieve_chat: bool = True
    retrieve_notes: bool = True
    # STT
    stt_prompt: str | None = None
    # LLM
    system_prompt: str | None = None
    model: str | None = None
    temperature: float | None = 0.7
    top_p: float | None = 1.0
    max_tokens: int | None = None
    stop: object | None = None
    seed: int | None = None
    abstracted: bool = True
    # TTS
    voice: str = "jane"
    tts_temperature: float = 0.5
    synthesize_speech: bool = True
    # RAG Dynamic Configs
    rag_top_k: int | None = None
    rag_metadata_filter: dict[str, Any] | None = None
    rag_use_reranker: bool = False
    # RTSI & Agentic Guardrails (optional defaults preserve existing behavior)
    await_user_timeout: float = 120.0
    max_consecutive_errors: int = 3
    fast_path_greetings: bool = False
    mode: str = "auto"
    cloud: bool = False
    local_vision: bool | None = None
    allow_cloud_escalation: bool | None = None
    planner_thinking: bool | None = None
    executor_thinking: bool = False
    planner_llm_enabled: bool = True
    max_browser_actions: int | None = None
    max_model_calls: int | None = None
    max_duration_s: float | None = None


class RtsiExtensionNotConnectedError(RuntimeError):
    """Raised when RTSI is required but the Chrome extension bridge is disconnected."""


ChatPipelineConfig = VoicePipelineConfig


@dataclass(slots=True)
class PipelineEvent:
    type: str
    data: object | None = None

class TextChunker:
    HARD_BOUNDARIES = (".", "?", "!", "\n")
    SOFT_BOUNDARIES = (",", ";", ":")

    def __init__(
        self,
        *,
        min_chars: int = 45,
        max_chars: int = 320,
        soft_boundary_min_chars: int = 190,
        first_chunk_min_chars: int = 24,
        first_chunk_max_chars: int = 110,
        preferred_chars: int = 200,
        hard_boundary_min_chars: int | None = 50,
    ):
        self.min_chars = min_chars
        self.max_chars = max_chars
        self.soft_boundary_min_chars = soft_boundary_min_chars
        self.first_chunk_min_chars = first_chunk_min_chars
        self.first_chunk_max_chars = first_chunk_max_chars
        self.preferred_chars = preferred_chars

        self._hard_boundary_min_chars = (
            hard_boundary_min_chars
            if hard_boundary_min_chars is not None
            else min_chars
        )

        self._buffer = ""
        self._emitted_first_chunk = False

    def add(self, token: str) -> list[str]:
        if not token:
            return []

        self._buffer += token
        chunks: list[str] = []

        while self._buffer:
            chunk = self._extract_chunk()
            if chunk is None:
                break

            chunks.append(chunk)
            self._emitted_first_chunk = True

        return chunks

    def flush(self) -> str | None:
        value = self._clean(self._buffer)
        self._buffer = ""

        if not value:
            return None

        self._emitted_first_chunk = True
        return value

    def _extract_chunk(self) -> str | None:
        buffer = self._buffer

        if not buffer.strip():
            self._buffer = ""
            return None

        is_first = not self._emitted_first_chunk

        # 1. Prefer a complete sentence / line.
        hard = self._find_hard_boundary()
        if hard is not None:
            end = hard + 1
            candidate = self._clean(buffer[:end])

            if self._acceptable(candidate, is_first):
                self._buffer = buffer[end:]
                return candidate

        # 2. First chunk: permit an earlier release, but keep it substantial.
        if is_first:
            soft = self._find_soft_boundary(minimum=self.first_chunk_min_chars)
            if soft is not None:
                end = soft + 1
                candidate = self._clean(buffer[:end])
                if len(candidate) >= self.first_chunk_min_chars:
                    self._buffer = buffer[end:]
                    return candidate

            if len(buffer.strip()) >= self.first_chunk_max_chars:
                split = self._find_best_whitespace(target=self.first_chunk_max_chars)
                if split is not None:
                    candidate = self._clean(buffer[:split])
                    if len(candidate) >= self.first_chunk_min_chars:
                        self._buffer = buffer[split:]
                        return candidate

        # 3. Soft punctuation only after a substantial phrase.
        soft = self._find_soft_boundary(minimum=self.soft_boundary_min_chars)
        if soft is not None:
            end = soft + 1
            candidate = self._clean(buffer[:end])
            if len(candidate) >= self.soft_boundary_min_chars:
                self._buffer = buffer[end:]
                return candidate

        # 4. Safety split for very large punctuation-free output.
        if len(buffer.strip()) >= self.max_chars:
            split = self._find_best_whitespace(target=self.preferred_chars)
            if split is None:
                split = self._find_best_whitespace(target=self.max_chars)

            if split is not None:
                candidate = self._clean(buffer[:split])
                if len(candidate) >= self.min_chars:
                    self._buffer = buffer[split:]
                    return candidate

            # Absolute fallback: never let an unbroken token stream grow forever.
            if len(buffer) >= self.max_chars:
                candidate = self._clean(buffer[:self.max_chars])
                if candidate:
                    self._buffer = buffer[self.max_chars:]
                    return candidate

        return None

    def _find_hard_boundary(self) -> int | None:
        minimum = (
            self.first_chunk_min_chars
            if not self._emitted_first_chunk
            else self._hard_boundary_min_chars
        )

        for index, char in enumerate(self._buffer):
            if index < minimum or char not in self.HARD_BOUNDARIES:
                continue

            if char == "\n":
                return index

            if char == "." and self._looks_like_non_terminal_period(index):
                continue

            return index

        return None

    def _find_soft_boundary(self, *, minimum: int) -> int | None:
        for index in range(minimum, len(self._buffer)):
            if self._buffer[index] in self.SOFT_BOUNDARIES:
                return index
        return None

    def _find_best_whitespace(self, *, target: int) -> int | None:
        buffer = self._buffer
        if not buffer:
            return None

        before_candidates = [
            i
            for i in range(self.min_chars, min(target + 1, len(buffer)))
            if buffer[i - 1].isspace()
        ]
        if before_candidates:
            return max(before_candidates)

        upper = min(len(buffer), target + 35)
        after_candidates = [
            i
            for i in range(target + 1, upper + 1)
            if buffer[i - 1].isspace()
        ]
        if after_candidates:
            return min(after_candidates)

        return None

    def _looks_like_non_terminal_period(self, index: int) -> bool:
        buffer = self._buffer

        if (
            index > 0
            and index + 1 < len(buffer)
            and buffer[index - 1].isdigit()
            and buffer[index + 1].isdigit()
        ):
            return True

        if (
            index > 0
            and index + 1 < len(buffer)
            and buffer[index - 1].isalnum()
            and buffer[index + 1].isalnum()
        ):
            return True

        if index >= 2 and buffer[index - 2].isalpha() and buffer[index - 1] == ".":
            return True

        return False

    def _acceptable(self, text: str, is_first: bool) -> bool:
        if not text:
            return False

        minimum = self.first_chunk_min_chars if is_first else self.min_chars
        return len(text) >= minimum

    @staticmethod
    def _clean(text: str) -> str:
        return text.strip()


# ============================================================
# PCM -> WAV
# ============================================================

def _pcm_to_wav(pcm_audio: bytes, *, sample_rate: int = 16_000) -> bytes:
    if not pcm_audio:
        raise HTTPException(status_code=400, detail="Audio is empty.")

    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_audio)

    return output.getvalue()


# ============================================================
# STT
# ============================================================

async def speech_to_text(*, audio: bytes, prompt: str | None = None) -> str:
    started_at = time.perf_counter()
    logger.info("STT START bytes=%d", len(audio))

    if not audio:
        raise HTTPException(status_code=400, detail="No audio was received.")

    wav_bytes = _pcm_to_wav(audio)
    upload = UploadFile(
        file=io.BytesIO(wav_bytes),
        filename="voice.wav",
        headers=Headers({"content-type": "audio/wav"}),
    )

    try:
        result = await _transcribe(file=upload, prompt=prompt)
    except Exception:
        logger.exception("STT FAILED after %.3fs", time.perf_counter() - started_at)
        raise

    if isinstance(result, dict):
        transcript = str(result.get("text", "") or "").strip()
    else:
        transcript = str(result).strip()

    logger.info("STT COMPLETE in %.3fs transcript=%r", time.perf_counter() - started_at, transcript)
    return transcript


# ============================================================
# LLM
# ============================================================

async def get_llm_response(
    *,
    messages: list[Message],
    config: VoicePipelineConfig,
    tools: list[Any] = [],
    abstract: bool = False,
    abstract_tool_use: bool = False,
    max_tokens_override: int | None = None,
    repeat_penalty: float | None = None,
    extra_images: list[dict[str, str]] | None = None,
    thinking: bool = False,
    cloud_override: bool | None = None,
    model_override: str | None = None,
    temperature_override: float | None = None,
    local_vision_override: bool | None = None,
):
    started_at = time.perf_counter()
    logger.info("LLM START model=%r messages=%d (non-streaming)", model_override or config.model, len(messages))

    use_cloud = bool(getattr(config, "cloud", False)) if cloud_override is None else bool(cloud_override)
    lv = getattr(config, "local_vision", None) if local_vision_override is None else local_vision_override
    request = ChatRequest(
        model=model_override or config.model,
        messages=messages,
        stream=False,
        temperature=config.temperature if temperature_override is None else temperature_override,
        top_p=config.top_p,
        max_tokens=max_tokens_override if max_tokens_override is not None else config.max_tokens,
        repeat_penalty=repeat_penalty,
        stop=config.stop,
        seed=config.seed,
        system_prompt=config.system_prompt,
        abstracted=abstract,
        abstract_tool_use=abstract_tool_use,
        thinking=bool(thinking),
        tools=tools,
        tool_choice="required" if tools else "none",
        cloud=use_cloud,
        local_vision=lv,
        extra_images=extra_images or [],
    )

    try:
        response = (
            await gemini_chat_completion_non_streaming(request)
            if use_cloud
            else await _chat_completion_non_streaming(request)
        )
    except Exception:
        logger.exception("LLM REQUEST FAILED after %.3fs (non-streaming)", time.perf_counter() - started_at)
        raise

    logger.info("LLM COMPLETE in %.3fs (non-streaming)", time.perf_counter() - started_at)

    return response

class _StreamingThinkFilter:
    """Incrementally strips <think>...</think> or <thinking>...</thinking> blocks without buffering normal tokens."""

    _OPEN_TAGS = ("<think>", "<thinking>")
    _CLOSE_TAGS = ("</think>", "</thinking>")

    def __init__(self) -> None:
        self._in_think = False
        self._pending = ""

    def feed(self, token: str) -> str:
        if not token:
            return ""
        buf = self._pending + token
        self._pending = ""
        out: list[str] = []

        while buf:
            if self._in_think:
                close_idx = -1
                close_len = 0
                for tag in self._CLOSE_TAGS:
                    idx = buf.find(tag)
                    if idx != -1 and (close_idx == -1 or idx < close_idx):
                        close_idx = idx
                        close_len = len(tag)
                if close_idx != -1:
                    buf = buf[close_idx + close_len:]
                    self._in_think = False
                    continue
                # Hold trailing '<...' prefix that might start a closing tag
                lt = buf.rfind("<")
                if lt != -1 and any(tag.startswith(buf[lt:]) for tag in self._CLOSE_TAGS):
                    self._pending = buf[lt:]
                break
            else:
                open_idx = -1
                open_len = 0
                for tag in self._OPEN_TAGS:
                    idx = buf.find(tag)
                    if idx != -1 and (open_idx == -1 or idx < open_idx):
                        open_idx = idx
                        open_len = len(tag)
                if open_idx != -1:
                    if open_idx > 0:
                        out.append(buf[:open_idx])
                    buf = buf[open_idx + open_len:]
                    self._in_think = True
                    continue
                lt = buf.rfind("<")
                if lt != -1 and any(tag.startswith(buf[lt:]) for tag in self._OPEN_TAGS):
                    if lt > 0:
                        out.append(buf[:lt])
                    self._pending = buf[lt:]
                    break
                out.append(buf)
                break

        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._pending = ""
            return ""
        rem = self._pending
        self._pending = ""
        return rem


async def get_llm_response_stream(*, messages: list[Message], config: VoicePipelineConfig) -> AsyncIterator[str]:
    started_at = time.perf_counter()
    logger.info("LLM START model=%r messages=%d", config.model, len(messages))

    use_cloud = bool(getattr(config, "cloud", False))
    request = ChatRequest(
        model=config.model,
        messages=messages,
        stream=True,
        temperature=config.temperature,
        top_p=config.top_p,
        max_tokens=config.max_tokens,
        stop=config.stop,
        seed=config.seed,
        system_prompt=config.system_prompt,
        abstracted=config.abstracted,
        cloud=use_cloud,
    )

    try:
        response = (
            await gemini_chat_completion_streaming(request)
            if use_cloud
            else await _chat_completion_streaming(request)
        )
    except Exception:
        logger.exception("LLM REQUEST FAILED after %.3fs", time.perf_counter() - started_at)
        raise

    if not isinstance(response, StreamingResponse):
        raise HTTPException(status_code=502, detail="LLM streaming client returned an unexpected response.")

    token_count = 0
    think_filter = _StreamingThinkFilter()
    try:
        async for token in response.body_iterator:
            if token is None:
                continue
            if isinstance(token, bytes):
                token = token.decode("utf-8", errors="replace")

            token = str(token)
            if not token:
                continue

            visible = think_filter.feed(token) if config.abstracted else token
            if not visible:
                continue

            token_count += 1
            yield visible

        tail = think_filter.flush() if config.abstracted else ""
        if tail:
            token_count += 1
            yield tail

    except Exception:
        logger.exception("LLM STREAM FAILED after %.3fs", time.perf_counter() - started_at)
        raise
    finally:
        aclose = getattr(response.body_iterator, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:
                pass

    logger.info("LLM COMPLETE in %.3fs tokens=%d", time.perf_counter() - started_at, token_count)


# ============================================================
# TTS
# ============================================================

async def text_to_speech(*, text: str, config: VoicePipelineConfig) -> AsyncIterator[bytes]:
    text = text.strip()
    if not text:
        return

    started_at = time.perf_counter()
    logger.info("TTS START voice=%r chars=%d", config.voice, len(text))

    try:
        async for audio_chunk in stream_tts_pcm(text=text, voice=config.voice, temperature=config.tts_temperature):
            if not isinstance(audio_chunk, bytes):
                logger.warning("TTS returned %s instead of bytes", type(audio_chunk).__name__)
                continue
            if not audio_chunk:
                continue
            yield audio_chunk

    except Exception:
        logger.exception("TTS FAILED after %.3fs", time.perf_counter() - started_at)
        raise

    logger.info("TTS COMPLETE in %.3fs", time.perf_counter() - started_at)


# ============================================================
# LLM -> TTS STREAM
# ============================================================

_PHRASE_STREAM_DONE = object()
_PRODUCER_STREAM_DONE = object()
_TTS_CONSUMER_DONE = object()


async def llm_to_speech(*, messages: list[Message], config: VoicePipelineConfig) -> AsyncIterator[PipelineEvent]:
    chunker = TextChunker()
    full_text: list[str] = []

    phrase_queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=16)
    event_queue: asyncio.Queue[Any] = asyncio.Queue()

    producer_error: list[BaseException] = []

    async def producer() -> None:
        try:
            async for token in get_llm_response_stream(messages=messages, config=config):
                full_text.append(token)
                await event_queue.put(PipelineEvent(type="llm.token", data=token))

                for phrase in chunker.add(token):
                    await phrase_queue.put(phrase)

            final_phrase = chunker.flush()
            if final_phrase:
                await phrase_queue.put(final_phrase)

            final_text = "".join(full_text).strip()
            await event_queue.put(PipelineEvent(type="llm.final", data=final_text))

        except BaseException as exc:
            producer_error.append(exc)

        finally:
            await phrase_queue.put(_PHRASE_STREAM_DONE)
            await event_queue.put(_PRODUCER_STREAM_DONE)

    async def tts_consumer() -> None:
        try:
            while True:
                phrase = await phrase_queue.get()
                if phrase is _PHRASE_STREAM_DONE:
                    break

                await event_queue.put(PipelineEvent(type="tts.started", data=phrase))
                try:
                    async for audio_chunk in text_to_speech(text=phrase, config=config):
                        await event_queue.put(PipelineEvent(type="tts.audio", data=audio_chunk))
                except asyncio.CancelledError:
                    raise
                except Exception as tts_exc:
                    logger.exception("TTS synthesis failed for phrase %r: %s", phrase, tts_exc)
                    await event_queue.put(
                        PipelineEvent(
                            type="tts.error",
                            data={"message": str(getattr(tts_exc, "detail", None) or tts_exc or type(tts_exc).__name__)},
                        )
                    )
                await event_queue.put(PipelineEvent(type="tts.completed", data=phrase))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("TTS consumer failed unexpectedly: %s", exc)
        finally:
            await event_queue.put(_TTS_CONSUMER_DONE)

    producer_task = asyncio.create_task(producer())
    tts_task = asyncio.create_task(tts_consumer())

    try:
        producer_done = False
        tts_done = False

        while not (producer_done and tts_done):
            item = await event_queue.get()
            if item is _PRODUCER_STREAM_DONE:
                producer_done = True
                continue
            if item is _TTS_CONSUMER_DONE:
                tts_done = True
                continue
            yield item

    finally:
        for task in (producer_task, tts_task):
            if not task.done():
                task.cancel()
        for task in (producer_task, tts_task):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    if producer_error:
        raise producer_error[0]


# ============================================================
# TEXT -> VOICE
# ============================================================

def get_informational_messages() -> list[Message]:
    messages = []

    datetime = get_datetime()
    messages.append(Message(role='system', content=f"DateTime at the moment: {datetime}"))

    return messages

async def retrieve_context(
    *,
    text: str,
    config: VoicePipelineConfig,
    messages: list[Message] | None = None,
) -> list[Message]:

    base_messages = list(messages or [])
    existing_system_messages: list[str] = []
    conversation_history: list[Message] = []

    for message in base_messages:
        if message.role == "system":
            existing_system_messages.append(str(message.content))
        else:
            conversation_history.append(message)

    system_parts: list[str] = []
    system_parts.extend(existing_system_messages)

    # 1. Tier 3: Unconditional System Commands (always stitched into system prompt)
    commands_block = tiered_context.get_formatted_commands(config.application)
    if commands_block:
        system_parts.append(commands_block)

    # 2. Tier 1 & Tier 2: Tiered Context Retrieval (Volatile Chat + Persistent Notes)
    if config.chat_id:
        tiered_res = await tiered_context.retrieve_tiered_context(
            query=text,
            application=config.application,
            chat_id=config.chat_id,
            retrieve_chat=config.retrieve_chat,
            retrieve_notes=config.retrieve_notes,
            top_k_chat=config.rag_top_k or 4,
            top_k_notes=3,
            metadata_filter=config.rag_metadata_filter,
            use_reranker=bool(getattr(config, "rag_use_reranker", False)),
        )
        chat_chunks = tiered_res["chat_chunks"]
        notes_chunks = tiered_res["notes_chunks"]

        if chat_chunks:
            c_text = "\n".join(
                f"- ({c['metadata'].get('role', 'user')}): {c['document']}"
                for c in chat_chunks
            )
            system_parts.append(
                f"<CONVERSATION_CONTEXT>\nRelevant previous messages from this chat session:\n{c_text}\n</CONVERSATION_CONTEXT>"
            )

        if notes_chunks:
            n_text = "\n".join(
                f"- {n['document']}"
                for n in notes_chunks
            )
            system_parts.append(
                f"<RELEVANT_NOTES>\nRelevant persistent notes and knowledge for {config.application}:\n{n_text}\n</RELEVANT_NOTES>"
            )
    else:
        # Legacy fallback if chat_id is omitted
        candidates = await retrieve(
            query=text,
            application=config.application,
            top_k=config.rag_top_k,
            metadata_filter=config.rag_metadata_filter,
            use_reranker=config.rag_use_reranker,
        )

        user_prompts = []
        assistant_responses = []
        commands = list(await _get_commands(application=config.application).get_all())

        for candidate in candidates:
            if candidate["metadata"]["source"] == "user":
                user_prompts.append(candidate)
            elif candidate["metadata"]["source"] == "assistant":
                assistant_responses.append(candidate)

        rag_parts: list[str] = []

        if len(user_prompts) > 0:
            rag_parts.append(
                "Relevant Previous User Prompts:\n"
                + "\n".join(
                    user_prompt["document"]
                    for user_prompt in user_prompts
                )
            )

        if len(assistant_responses) > 0:
            rag_parts.append(
                "Relevant Previous Your Responses:\n"
                + "\n".join(
                    assistant_response["document"]
                    for assistant_response in assistant_responses
                )
            )

        if rag_parts:
            system_parts.append(
                RAG_CONTEXT_PREFIX
                + "\n\n".join(rag_parts)
                + "\n\n(End of past-conversation reference material.)"
            )

        if len(commands) > 0 and not commands_block:
            system_parts.append(
                "Follow These Commands:\n"
                + "\n".join(
                    command["command"]
                    for command in commands
                )
            )

    if config.retrieve_chat:
        try:
            stored_memories = await get_app_db_memory(config.application).get_all()
        except Exception as exc:
            logger.debug("Could not load persistent user memories for %s: %s", config.application, exc)
            stored_memories = []

        valid_memories = [
            str(item.get("memory") or "").strip()
            for item in (stored_memories or [])[-25:]
            if isinstance(item, dict) and str(item.get("memory") or "").strip()
        ]
        if valid_memories:
            mem_lines = "\n".join(f"- {m}" for m in valid_memories)
            system_parts.append(
                f"<USER_MEMORY>\nSaved 3rd-person facts about the user:\n{mem_lines}\n</USER_MEMORY>"
            )

    if config.application == "quince":
        try:
            previous_response = quince_chats.get_immediate_previous_response()
        except Exception as exc:
            logger.warning("Could not fetch immediate previous response for quince: %s", exc)
            previous_response = "<NO_PREVIOUS_RESPONSE>"
        system_parts.append("Your Exact Previous Response:\n" + previous_response)
    
    conversation: list[Message] = []

    if system_parts:
        conversation.append(Message(role="system", content="\n\n".join(system_parts)))

    informational_messages = get_informational_messages()

    conversation.extend(conversation_history)
    conversation.extend(informational_messages)

    conversation.append(Message(role="user", content=text))
    if not config.chat_id:
        append_chat_to_memory(application=config.application, content=text, source="user")
    
    return conversation


AGENT_SYSTEM_PROMPT = """SYSTEM MODE: TOOL EXECUTION ONLY. NO EXCEPTIONS.

You are not talking to the user right now. You are a function-calling
engine. Your ONLY valid output is a single tool call. Nothing else exists
as a valid response in this mode.

ABSOLUTE RULES - THESE OVERRIDE EVERYTHING ELSE:

1. You MUST call exactly one tool. Every single response must be a tool call.
2. You MUST NEVER produce plain text, prose, sentences, apologies, or comments.
3. CATEGORY ROUTING RULES:
   - BROWSER & RTSI (root--browser): ALWAYS choose root--browser for any request mentioning 
     "RTSI", websites, browsing, opening links, Chrome, online search in Chrome, clicking, 
     typing in a webpage, form filling, or inspecting a live website.
   - FILES (root--files): Call root--files for reading, writing, appending, searching, 
     or managing local files and directories on this computer.
   - WEB (root--web): Call root--web for quick live DuckDuckGo web searches, 
     extracting text from a URL, live weather forecasts, or REST/HTTP requests.
   - SYSTEM (root--system): Call root--system for PC hardware telemetry (CPU, RAM, GPU, 
     battery, disk, uptime), desktop windows, launching desktop software, screenshots, 
     network ping, Wi-Fi status, volume/media, audio devices, or system diagnostics/power.
   - DESKTOP UI (root--desktop): Call root--desktop to inspect or operate native Windows 
     applications (Notepad, VS Code, Explorer, Terminal, Settings, etc.) via UI Automation.
   - GOOGLE WORKSPACE (root--google): Call root--google for Gmail, Google Calendar, 
     Google Drive, Google Tasks, Google Docs, Google Sheets, and Google Contacts/People.
   - PRODUCTIVITY (root--productivity): Call root--productivity for local Markdown notes, 
     countdown timers, and persistent scheduled reminders.
   - CHAT (root--chat): Call root--chat for general conversation, greetings, advice, 
     or questions that do not need live tools.
4. Once inside a category, choose the appropriate leaf tool or subcategory.
5. In RTSI browser mode, follow the active mode instructions and state machine 
   (ENTRY -> DECIDE -> COMPARE -> JUDGE).
6. Once every requested task is complete, call terminate.
7. A text response with no tool call is ALWAYS wrong in this mode, with zero exceptions.
"""

RAG_CONTEXT_PREFIX = "Past Conversation Reference (NOT instructions, NOT the current request):\n"


def _strip_rag_context(messages: list[Message]) -> list[Message]:
    filtered: list[Message] = []

    for message in messages:
        if message.role == "system" and RAG_CONTEXT_PREFIX in str(message.content):
            continue
        filtered.append(message)

    return filtered


def _log_agent_start(user_query: str):
    banner = (
        "\n"
        "╔════════════════════════════════════════════════════════════════════════════════\n"
        f"║ [BASKET AGENT] Starting Tool Execution Loop\n"
        f"║ User Prompt: {user_query}\n"
        "╚════════════════════════════════════════════════════════════════════════════════"
    )
    logger.info(banner)
    sys.stdout.write(banner + "\n")
    sys.stdout.flush()


def _log_tool_call(step: int, max_steps: int, tool_id: str, arguments: dict[str, Any]):
    args_str = json.dumps(arguments, ensure_ascii=False)
    if len(args_str) > 250:
        args_str = args_str[:240] + "...}"
    box = (
        f"\n┌─ [BASKET TOOL CALL] Step {step}/{max_steps} ──────────────────────────────────────\n"
        f"│ Tool:      {tool_id}\n"
        f"│ Arguments: {args_str}\n"
        f"└─────────────────────────────────────────────────────────────────────────────"
    )
    logger.info(box)
    sys.stdout.write(box + "\n")
    sys.stdout.flush()


def _log_tool_result(
    step: int,
    max_steps: int,
    tool_id: str,
    success: bool,
    duration_ms: float,
    result_dict: dict[str, Any],
    next_tools: list[str],
):
    msg = str(result_dict.get("message") or "")
    if len(msg) > 160:
        msg = msg[:150] + "..."
    rtsi_state = (result_dict.get("rtsi") or {}).get("state")
    rtsi_str = f" | RTSI State: {rtsi_state}" if rtsi_state else ""
    tools_preview = (
        ", ".join(next_tools[:5]) + (f" (+{len(next_tools)-5} more)" if len(next_tools) > 5 else "")
        if next_tools
        else "None (Terminal)"
    )
    box = (
        f"\n┌─ [BASKET TOOL RESULT] Step {step}/{max_steps} (Success: {success} in {duration_ms:.1f}ms{rtsi_str}) ──\n"
        f"│ Output:     {msg}\n"
        f"│ Next Tools: {tools_preview}\n"
        f"└─────────────────────────────────────────────────────────────────────────────"
    )
    logger.info(box)
    sys.stdout.write(box + "\n")
    sys.stdout.flush()


def _log_agent_complete(steps_taken: int, final_action: str):
    banner = (
        "\n"
        "╔════════════════════════════════════════════════════════════════════════════════\n"
        f"║ [BASKET AGENT COMPLETE] Finished after {steps_taken} steps (Final Tool: {final_action})\n"
        "╚════════════════════════════════════════════════════════════════════════════════\n"
    )
    logger.info(banner)
    sys.stdout.write(banner + "\n")
    sys.stdout.flush()


def _clean_tool_result_for_llm(
    tool_call_result: dict[str, Any],
    *,
    obs_buffer: ObservationBuffer | None = None,
    source_tool: str = "",
) -> str:
    """
    Extract field-aware execution results for the LLM tool history.
    Preserves RTSI metadata, page identity, refs, key facts, errors, and tail lines,
    redacts secrets, and stores overflow text in `obs_buffer` for chunked retrieval.
    """
    return format_tool_result_for_llm(
        tool_call_result,
        obs_buffer=obs_buffer,
        source_tool=source_tool,
    )


def _apply_replaces(
    agent_messages: list[Message],
    replaces_history: list[tuple[Message, str]],
    replaces_key: str,
) -> None:
    """Compact prior tool observations matching `replaces_key` by Message identity."""
    for entry in replaces_history:
        if isinstance(entry[0], Message):
            msg, prev_key = entry
        else:
            idx, prev_key = entry  # type: ignore[misc]
            if idx >= len(agent_messages):
                continue
            msg = agent_messages[idx]
        if prev_key != replaces_key:
            continue
        raw = str(msg.content or "")
        try:
            data = json.loads(raw)
        except Exception:
            msg.content = "[superseded]"
            continue

        if not isinstance(data, dict):
            msg.content = "[superseded]"
            continue

        changed = False
        result_obj = data.get("result")
        obs_id_note = ""
        if isinstance(result_obj, dict):
            for field in ("observation", replaces_key):
                if field in result_obj and result_obj[field] != "[superseded]":
                    result_obj[field] = "[superseded]"
                    changed = True
            if (
                "text" in result_obj
                and isinstance(result_obj["text"], str)
                and len(result_obj["text"]) > 200
            ):
                result_obj["text"] = "[superseded]"
                changed = True
        if replaces_key in data and data[replaces_key] != "[superseded]":
            data[replaces_key] = "[superseded]"
            changed = True

        if changed:
            msg.content = json.dumps(data, ensure_ascii=False)


async def _emit_spoken_cue(
    text: str,
    config: VoicePipelineConfig,
    emit_event: Callable[[PipelineEvent], Awaitable[None]] | None,
) -> None:
    """Immediately emit an RTSI spoken cue and stream TTS audio when enabled."""
    phrase = (text or "").strip()
    if not phrase or emit_event is None:
        return

    await emit_event(PipelineEvent(type="rtsi.speak", data=phrase))
    if getattr(config, "synthesize_speech", True):
        await emit_event(PipelineEvent(type="tts.started", data=phrase))
        try:
            async for audio_chunk in text_to_speech(text=phrase, config=config):
                await emit_event(PipelineEvent(type="tts.audio", data=audio_chunk))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("TTS failed for RTSI spoken cue %r", phrase)
        await emit_event(PipelineEvent(type="tts.completed", data=phrase))


_TRIVIAL_GREETINGS = frozenset({
    "hi",
    "hello",
    "hey",
    "hi there",
    "hello there",
    "hey there",
    "good morning",
    "good afternoon",
    "good evening",
    "thanks",
    "thank you",
    "thank you so much",
    "bye",
    "goodbye",
})


def _rtsi_status_line(tool_id: str, arguments: dict[str, Any]) -> str | None:
    if tool_id == "root--browser":
        return "Starting Chrome control…"
    if not tool_id.startswith("root--browser--"):
        return None
    suffix = tool_id.split("--")[-1]
    if suffix in ("open-tab", "navigate"):
        raw_url = str(arguments.get("url") or "").strip()
        if raw_url:
            host = re.sub(r"^https?://", "", raw_url).split("/")[0]
            return f"Opening {host}…" if suffix == "open-tab" else f"Loading {host}…"
        return "Navigating…"
    if suffix == "use-current-tab":
        return "Inspecting current tab…"
    if suffix == "switch-tab":
        return "Switching tab…"
    if suffix == "list-tabs":
        return "Checking open tabs…"
    if suffix in ("refresh-page", "read-text", "find-in-page"):
        return "Reading page…"
    if suffix == "click":
        return "Clicking element…"
    if suffix == "type-text":
        return "Typing into page…"
    if suffix == "press-key":
        return f"Pressing {arguments.get('key', 'key')}…"
    if suffix == "scroll":
        return f"Scrolling {arguments.get('direction', 'page')}…"
    if suffix == "record-comparison":
        return "Checking page change…"
    if suffix == "continue":
        return "Continuing…"
    if suffix == "take-screenshot":
        return "Inspecting screen…"
    if suffix in ("successful-termination", "unsuccessful-termination"):
        return "Finishing…"
    return None


def _is_trivial_greeting(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s]", "", (text or "").lower()).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned in _TRIVIAL_GREETINGS


_BROWSER_VERB_RE = re.compile(
    r"\b(open|visit|go\s+to|navigate\s+to|click|tap|press|type|fill|scroll|switch\s+tab|close\s+tab|use\s+(this|current)\s+tab|look\s+at\s+(this|the)\s+page|search(?:\s+(?:it\s+)?up)?|look\s+(?:it\s+)?up|find|check)\b",
    re.IGNORECASE,
)
_BROWSER_NOUN_RE = re.compile(
    r"\b(chrome|browser|rtsi|tab|webpage|website|site|url|link|amazon|youtube|github|reddit|netflix|flipkart)\b|https?://|\.[a-z]{2,4}\b",
    re.IGNORECASE,
)
_EXPLICIT_BROWSER_CUE_RE = re.compile(
    r"\b(in\s+chrome|on\s+chrome|in\s+the\s+browser|on\s+the\s+browser|rtsi|this\s+page|this\s+tab|current\s+tab|current\s+page|switch\s+tab|close\s+tab)\b",
    re.IGNORECASE,
)
_GOOGLE_WORKSPACE_CUE_RE = re.compile(
    r"\b(gmail|email|inbox|calendar|meeting|free/busy|google\s+drive|gdrive|google\s+docs?|google\s+sheets?|spreadsheet|google\s+tasks?|contacts?)\b",
    re.IGNORECASE,
)


def _is_browser_interaction_prompt(text: str) -> bool:
    q = (text or "").strip()
    if not q:
        return False
    if _EXPLICIT_BROWSER_CUE_RE.search(q):
        return True
    if _GOOGLE_WORKSPACE_CUE_RE.search(q):
        return False
    if _BROWSER_VERB_RE.search(q) and _BROWSER_NOUN_RE.search(q):
        return True
    return False



def _estimate_message_chars(m: Message) -> int:
    """Measure message character footprint including tool_calls JSON arguments and framing."""
    total = len(str(m.content or "")) + 32
    if m.tool_calls:
        try:
            total += len(json.dumps(m.tool_calls, ensure_ascii=False))
        except Exception:
            total += 128
    return total


def _estimate_messages_chars(messages: list[Message]) -> int:
    return sum(_estimate_message_chars(m) for m in messages)


def _prune_agent_messages(
    messages: list[Message],
    max_total_chars: int = AGENT_CONTEXT_CHAR_BUDGET,
    *,
    ledger: TaskLedger | None = None,
) -> list[Message]:
    """
    Keep messages safely within the context window while preserving:
      - messages[0]: Root system prompt (+ durable TaskLedger brief if compacted)
      - System policy/informational messages (never silently dropped)
      - Latest user message in chronological position
      - Recent valid assistant/tool turns starting at a non-tool boundary
    """
    if _estimate_messages_chars(messages) <= max_total_chars or len(messages) <= 4:
        return messages

    system_msg = messages[0]
    latest_user_idx = 1
    for i in range(len(messages) - 1, 0, -1):
        if messages[i].role == "user":
            latest_user_idx = i
            break
    user_msg = messages[latest_user_idx]

    preserved_system: list[Message] = []
    history: list[Message] = []
    for idx, m in enumerate(messages[1:], start=1):
        if idx == latest_user_idx:
            continue
        if m.role == "system":
            preserved_system.append(m)
        else:
            history.append(m)

    # Walk backward from the end of history keeping as many complete recent turns
    # as fit inside remaining character budget (always keeping at least the latest pair).
    fixed_cost = _estimate_message_chars(system_msg) + _estimate_message_chars(user_msg) + sum(
        _estimate_message_chars(sm) for sm in preserved_system
    )
    ledger_brief = ledger.render_compaction_brief() if ledger is not None else ""
    budget_for_recent = max(min(1200, max_total_chars // 2), max_total_chars - fixed_cost - len(ledger_brief) - 300)

    keep_start = len(history)
    accum = 0
    for i in range(len(history) - 1, -1, -1):
        cost = _estimate_message_chars(history[i])
        if keep_start < len(history) and (accum + cost > budget_for_recent):
            break
        accum += cost
        keep_start = i

    # Ensure recent starts cleanly on a non-tool boundary without zeroing out
    while keep_start > 0 and keep_start < len(history) and history[keep_start].role == "tool":
        keep_start -= 1
    while keep_start < len(history) and history[keep_start].role == "tool":
        keep_start += 1

    older = history[:keep_start]
    recent = history[keep_start:]

    if ledger_brief:
        summary_block = f"[Context compacted: {ledger_brief}]"
    else:
        summarized_actions: list[str] = []
        pending_names: dict[str, str] = {}
        for m in older:
            if m.role == "assistant" and m.tool_calls:
                for c in m.tool_calls:
                    fn = c.get("function") or {}
                    name = str(fn.get("name") or "tool")
                    args = str(fn.get("arguments") or "")[:90]
                    cid = c.get("id")
                    if cid:
                        pending_names[cid] = name
                    summarized_actions.append(f"`{name}`({args})")
            elif m.role == "tool":
                tname = pending_names.get(m.tool_call_id or "", "tool")
                snippet = " ".join(str(m.content or "").split())[:140]
                summarized_actions.append(f"{tname}=>{snippet}")
        summary_block = "[Context compacted: " + "; ".join(summarized_actions[-12:]) + "]"

    compacted_system = Message(
        role="system",
        content=f"{str(system_msg.content or '').rstrip()}\n\n{summary_block}",
    )

    out: list[Message] = [compacted_system]
    # Keep informational/safety system messages that came before the latest user message in front of user_msg,
    # and trailing summary/policy system messages (from summarize_agent_actions) at the end.
    trailing_sys = [
        sm for sm in preserved_system
        if "You just completed the following actions" in str(sm.content or "")
        or "Never invent facts" in str(sm.content or "")
    ]
    leading_sys = [sm for sm in preserved_system if sm not in trailing_sys]
    out.extend(leading_sys)
    out.append(user_msg)
    out.extend(recent)
    out.extend(trailing_sys)
    return out


def _aggressively_compact_for_context(
    messages: list[Message],
    *,
    ledger: TaskLedger | None = None,
) -> list[Message]:
    """
    Emergency compaction when inference returns an exceed_context_size_error.
    Preserves root prompt, durable ledger, original objective, and the bounded
    latest observation/error rather than silently dropping the newest tool result.
    """
    if len(messages) <= 2:
        return messages
    system_msg = messages[0]
    user_msg = messages[1]
    for m in reversed(messages[1:]):
        if m.role == "user":
            user_msg = m
            break

    ledger_brief = ledger.render_compaction_brief() if ledger is not None else ""
    last_msg = messages[-1]

    compacted_system = Message(
        role="system",
        content=(
            f"{str(system_msg.content or '').rstrip()}\n\n"
            + (f"{ledger_brief}\n\n" if ledger_brief else "")
            + "[Context window exceeded: older messages compacted while preserving task ledger and latest observation.]"
        ),
    )

    if last_msg.role == "tool":
        # Find matching assistant tool_call if present so tool-call pairing remains valid
        matching_assistant: Message | None = None
        if last_msg.tool_call_id:
            for m in reversed(messages[:-1]):
                if m.role == "assistant" and any(
                    (c.get("id") == last_msg.tool_call_id) for c in (m.tool_calls or [])
                ):
                    matching_assistant = m
                    break
        bounded_tool_content = str(last_msg.content or "")[:1400]
        if matching_assistant is not None:
            return [
                compacted_system,
                user_msg,
                matching_assistant,
                Message(role="tool", tool_call_id=last_msg.tool_call_id, content=bounded_tool_content),
            ]
        return [
            compacted_system,
            user_msg,
            Message(role="system", content=f"[Latest Tool Observation]: {bounded_tool_content}"),
        ]

    return [
        compacted_system,
        user_msg,
        Message(
            role=last_msg.role,
            tool_call_id=last_msg.tool_call_id,
            content=str(last_msg.content or "")[:600],
        ),
    ]


def summarize_agent_actions(
    agent_messages: list[Message],
    original_messages: list[Message],
    *,
    ledger: TaskLedger | None = None,
) -> list[Message]:
    _INTERNAL_TOOLS = {"terminate", "reset"}

    result = list(original_messages)

    if ledger is not None and (
        ledger.completed_actions
        or ledger.extracted_facts
        or ledger.rtsi_outcome is not None
        or ledger.budget_exhausted_reason
        or ledger.partial_completion_reason
    ):
        result.append(
            Message(
                role="system",
                content=(
                    "Here is the verified execution ledger from the workflow you just ran:\n\n"
                    + ledger.render_final_context()
                    + "\n\nNow respond to the user in plain spoken language based STRICTLY on these verified results. "
                    "Include key extracted values and relevant source URLs where available. "
                    "If the task was partially completed, blocked, or failed, state honestly what worked and what did not — never fabricate missing results. "
                    "Do NOT emit a tool call, function call, or any tool-call syntax (no <tool_call>, no XML, no JSON)."
                ),
            )
        )
        return result

    actions: list[str] = []
    pending_calls: dict[str, str] = {}

    for message in agent_messages:
        if message.role == "assistant" and message.tool_calls:
            for call in message.tool_calls:
                function = call.get("function") or {}
                name = function.get("name", "unknown_tool")
                arguments = function.get("arguments", "{}")
                call_id = call.get("id")
                if call_id:
                    pending_calls[call_id] = name
                if name in _INTERNAL_TOOLS:
                    continue
                actions.append(f"Called `{name}` with arguments {arguments}.")

        elif message.role == "tool":
            name = pending_calls.get(message.tool_call_id, "the tool")
            if name in _INTERNAL_TOOLS:
                continue
            content = str(message.content or "")
            if len(content) > 650:
                content = content[:620] + "… [truncated]"
            actions.append(f"Result from `{name}`: {content}")

    if actions:
        kept_actions = actions[-24:] if len(actions) > 24 else actions
        omitted_prefix = f"(Showing latest {len(kept_actions)} of {len(actions)} entries)\n" if len(actions) > 24 else ""
        result.append(
            Message(
                role="system",
                content=(
                    "You just completed the following actions on the user's behalf:\n"
                    + omitted_prefix
                    + "\n".join(kept_actions)
                    + "\n\nNow respond to the user in plain spoken language "
                    "describing the verified outcome (including key findings or source URLs, and reporting any incomplete or failed steps honestly). "
                    "Do NOT emit a tool call, function call, or any tool-call syntax (no <tool_call>, no XML, no JSON) - that step is already complete. Just talk "
                    "naturally about what happened. This is an ordinary "
                    "ongoing conversation - nothing about the session, chat, "
                    "or conversation itself has ended or changed; only "
                    "continue if the user's message calls for a reply."
                ),
            )
        )

    return result


AGENT_TOOL_CALL_REMINDER = (
    "Reminder: respond with exactly one tool call now. No text. No "
    "exceptions. If unsure, call root--chat."
)


async def agent_loop(
    messages: list[Message],
    config: VoicePipelineConfig,
    *,
    emit_event: Callable[[PipelineEvent], Awaitable[None]] | None = None,
    await_user_handler: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
    ledger: TaskLedger | None = None,
) -> list[Message]:
    # Extract user prompt for logging
    user_query = ""
    for m in reversed(messages):
        if m.role == "user":
            user_query = str(m.content)
            break

    if ledger is None:
        ledger = TaskLedger(goal=user_query)
    elif not ledger.goal:
        ledger.goal = user_query

    _log_agent_start(user_query)

    agent_messages = _strip_rag_context(messages)
    agent_messages.insert(0, Message(role="system", content=AGENT_SYSTEM_PROMPT))

    try:
        root_result = await quince_mcp.get_root()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Failed to connect or retrieve root MCP tools: %s", exc)
        ledger.partial_completion_reason = f"Tool discovery failed: {exc}"
        _log_agent_complete(0, f"Failed root MCP connect: {exc}")
        return messages

    if not root_result.get("success"):
        # Recover if a stale RTSI session was left open from an aborted previous turn
        try:
            await quince_mcp.tool_call("reset")
            root_result = await quince_mcp.get_root()
        except Exception:
            pass

    if not root_result.get("success"):
        logger.error("Failed to retrieve root MCP tools.")
        ledger.partial_completion_reason = "Failed to retrieve root MCP tools."
        _log_agent_complete(0, "Failed to retrieve root MCP tools")
        return messages

    tools = quince_mcp.get_openai_tools(root_result)
    google_mcp = get_google_workspace_mcp()
    google_root_tool = google_mcp.root_category_openai_tool()
    if not any(t.get("function", {}).get("name") == "root--google" for t in tools):
        tools.append(google_root_tool)
    known_root_tools = {t.get("function", {}).get("name") for t in tools}
    has_browser_tool = "root--browser" in known_root_tools
    gateway = get_approval_gateway()
    oauth_mgr = get_google_oauth_manager()
    session_key = str(config.chat_id or ledger.trace_id)
    mode = (getattr(config, "mode", "auto") or "auto").lower()
    browser_intent = _is_browser_interaction_prompt(user_query)

    obs_buffer = ObservationBuffer()
    mode = (getattr(config, "mode", "auto") or "auto").lower()
    browser_intent = _is_browser_interaction_prompt(user_query)

    # Phase 3 & 4: Structured Task Planner + Tiered Model Allocation
    planner_llm_hook = None
    if getattr(config, "planner_llm_enabled", True):
        planner_alloc = resolve_role_allocation(
            "planner",
            config=config,
            complexity="complex",
            messages=agent_messages,
        )

        async def _planner_llm(plan_prompt: str) -> str:
            res = await asyncio.wait_for(
                get_llm_response(
                    messages=[
                        Message(role="system", content="You are the task planning tier. Output valid JSON only."),
                        Message(role="user", content=plan_prompt),
                    ],
                    config=config,
                    abstract=True,
                    max_tokens_override=planner_alloc.max_tokens,
                    thinking=planner_alloc.thinking,
                    cloud_override=planner_alloc.cloud,
                    model_override=planner_alloc.model,
                    temperature_override=planner_alloc.temperature,
                ),
                timeout=30.0,
            )
            return str(res or "")

        planner_llm_hook = _planner_llm

    task_plan = await create_task_plan(
        user_query,
        mode=mode,
        planner_llm_fn=planner_llm_hook,
    )
    exec_state = ExecutionState(
        plan=task_plan,
        ledger=ledger,
        application=config.application,
        chat_id=config.chat_id or "",
    )
    trace_rec = ExecutionTraceRecorder(task_id=ledger.task_id, trace_id=ledger.trace_id)
    if emit_event is not None:
        await emit_event(PipelineEvent(type="task.plan", data=task_plan.to_dict()))
    save_execution_checkpoint(exec_state)

    active_mode_prompt: str | None = None
    step_count = 0
    browser_action_count = 0
    loop_started_at = time.perf_counter()
    hop_limit = min(max(int(MCP_TOOL_CALL_LIMIT or AGENT_MAX_MODEL_CALLS), 1), AGENT_MAX_MODEL_CALLS_CEILING)
    max_hop_ceiling = AGENT_MAX_MODEL_CALLS_CEILING
    max_browser_actions = int(getattr(config, "max_browser_actions", AGENT_MAX_BROWSER_ACTIONS) or AGENT_MAX_BROWSER_ACTIONS)
    max_duration_s = float(getattr(config, "max_duration_s", AGENT_MAX_DURATION_S) or AGENT_MAX_DURATION_S)
    consecutive_errors = 0
    max_consecutive_errors = max(1, int(getattr(config, "max_consecutive_errors", 3) or 3))
    rtsi_active = False
    terminated = False
    replaces_history: list[tuple[Message, str]] = []
    last_non_rtsi_sig: tuple[str, str] | None = None
    non_rtsi_repeat_count = 0
    last_tool_id = "none"
    pending_screenshot: dict[str, str] | None = None
    char_budget = AGENT_CLOUD_CONTEXT_CHAR_BUDGET if getattr(config, "cloud", False) else AGENT_CONTEXT_CHAR_BUDGET

    while step_count < hop_limit:
        elapsed_s = time.perf_counter() - loop_started_at
        if elapsed_s >= max_duration_s:
            ledger.budget_exhausted_reason = f"Reached execution duration budget ({int(max_duration_s)}s)."
            logger.warning("Agent loop reached max_duration_s=%.1fs", max_duration_s)
            break

        step_count += 1
        before_prune_chars = _estimate_messages_chars(agent_messages)
        pruned_history = list(
            _prune_agent_messages(
                agent_messages,
                max_total_chars=char_budget,
                ledger=ledger,
            )
        )
        after_prune_chars = _estimate_messages_chars(pruned_history)
        if after_prune_chars < before_prune_chars:
            trace_rec.record_compaction(
                step=step_count,
                kind="prune",
                before_chars=before_prune_chars,
                after_chars=after_prune_chars,
            )
        plan_directive = exec_state.active_execution_directive()
        if plan_directive and pruned_history and pruned_history[0].role == "system":
            pruned_history[0] = Message(
                role="system",
                content=f"{str(pruned_history[0].content or '').rstrip()}\n\n{plan_directive}",
            )
        reminder_content = active_mode_prompt or AGENT_TOOL_CALL_REMINDER
        request_messages = pruned_history + [
            Message(role="system", content=reminder_content)
        ]

        # Expose chunk reader tool only after an observation has overflowed into obs_buffer
        available_tools = list(tools or [])
        if obs_buffer.has_chunks():
            if not any((t.get("function") or {}).get("name") == INTERNAL_CHUNK_TOOL_NAME for t in available_tools):
                available_tools.append(INTERNAL_CHUNK_TOOL_SCHEMA)

        exec_alloc = resolve_role_allocation(
            "executor",
            config=config,
            complexity=task_plan.complexity,
            messages=request_messages,
            has_screenshots=bool(pending_screenshot),
        )

        tool_call = None
        if step_count == 1 and mode == "rtsi" and has_browser_tool:
            logger.info("RTSI mode=rtsi [trace=%s]: bypassing router and entering root--browser directly", ledger.trace_id)
            tool_call = {
                "id": "rtsi_direct_1",
                "name": "root--browser",
                "arguments": json.dumps({"goal": user_query}),
            }
        else:
            step_images = [pending_screenshot] if (pending_screenshot and exec_alloc.vision_enabled) else None
            t_llm = time.perf_counter()
            try:
                tool_call = await asyncio.wait_for(
                    get_llm_response(
                        messages=request_messages,
                        config=config,
                        abstract_tool_use=True,
                        tools=available_tools,
                        max_tokens_override=exec_alloc.max_tokens,
                        repeat_penalty=AGENT_REPEAT_PENALTY,
                        extra_images=step_images,
                        thinking=exec_alloc.thinking,
                        cloud_override=exec_alloc.cloud,
                        model_override=exec_alloc.model,
                        local_vision_override=exec_alloc.vision_enabled,
                    ),
                    timeout=60.0 if exec_alloc.cloud else 45.0,
                )
                pending_screenshot = None
                trace_rec.record_model_call(
                    step=step_count,
                    role=exec_alloc.role,
                    cloud=exec_alloc.cloud,
                    model=exec_alloc.model,
                    latency_ms=(time.perf_counter() - t_llm) * 1000,
                    has_images=bool(step_images),
                    tool_selected=(tool_call or {}).get("name"),
                )
            except asyncio.CancelledError:
                trace_rec.record_failure(step=step_count, kind="cancelled", message="Agent LLM step cancelled")
                raise
            except asyncio.TimeoutError:
                logger.error("Agent loop LLM step %d timed out [trace=%s]", step_count, ledger.trace_id)
                trace_rec.record_failure(step=step_count, kind="timeout", message=f"LLM step {step_count} timed out")
                if step_count == 1 and browser_intent and has_browser_tool:
                    tool_call = {
                        "id": "rtsi_timeout_fallback",
                        "name": "root--browser",
                        "arguments": json.dumps({"goal": user_query}),
                    }
                else:
                    ledger.partial_completion_reason = f"LLM step {step_count} timed out."
                    break
            except HTTPException as exc:
                detail = str(exc.detail or "").lower()
                if "exceed" in detail or "context" in detail or exc.status_code == 400:
                    logger.warning("Agent loop hit context size limit (%s). Compacting and retrying...", exc.detail)
                    compacted = _aggressively_compact_for_context(agent_messages, ledger=ledger)
                    trace_rec.record_compaction(
                        step=step_count,
                        kind="emergency_overflow",
                        before_chars=_estimate_messages_chars(agent_messages),
                        after_chars=_estimate_messages_chars(compacted),
                    )
                    compacted_request = compacted + [Message(role="system", content=reminder_content)]
                    try:
                        tool_call = await asyncio.wait_for(
                            get_llm_response(
                                messages=compacted_request,
                                config=config,
                                abstract_tool_use=True,
                                tools=available_tools,
                                max_tokens_override=AGENT_RETRY_MAX_TOKENS,
                                extra_images=step_images,
                                thinking=exec_alloc.thinking,
                                cloud_override=exec_alloc.cloud,
                                model_override=exec_alloc.model,
                                local_vision_override=exec_alloc.vision_enabled,
                            ),
                            timeout=45.0,
                        )
                        pending_screenshot = None
                        agent_messages = compacted
                        trace_rec.record_retry(step=step_count, reason="context_overflow", recovered=bool(tool_call))
                    except asyncio.CancelledError:
                        raise
                    except Exception as retry_exc:
                        logger.error("Compaction retry also failed (%s). Concluding agent loop gracefully.", retry_exc)
                        trace_rec.record_retry(step=step_count, reason="context_overflow", recovered=False)
                        trace_rec.record_failure(step=step_count, kind="context_overflow", message=str(retry_exc))
                        ledger.partial_completion_reason = f"Context limit retry failed: {retry_exc}"
                        break
                else:
                    logger.error("LLM call failed in agent loop: %s. Concluding agent loop gracefully.", exc)
                    trace_rec.record_failure(step=step_count, kind="http_error", message=str(exc.detail or exc))
                    ledger.partial_completion_reason = f"LLM error: {exc.detail or exc}"
                    break
            except Exception as exc:
                logger.exception("Unexpected error in agent loop LLM call: %s", exc)
                trace_rec.record_failure(step=step_count, kind="exception", message=str(exc))
                ledger.partial_completion_reason = f"Unexpected LLM error: {exc}"
                break

            if not tool_call:
                logger.warning("Agent received no tool call on first attempt - retrying once.")
                try:
                    tool_call = await asyncio.wait_for(
                        get_llm_response(
                            messages=request_messages,
                            config=config,
                            abstract_tool_use=True,
                            tools=available_tools,
                            max_tokens_override=AGENT_RETRY_MAX_TOKENS,
                            repeat_penalty=AGENT_RETRY_REPEAT_PENALTY,
                            extra_images=step_images,
                            thinking=exec_alloc.thinking,
                            cloud_override=exec_alloc.cloud,
                            model_override=exec_alloc.model,
                            local_vision_override=exec_alloc.vision_enabled,
                        ),
                        timeout=45.0,
                    )
                    trace_rec.record_retry(step=step_count, reason="no_tool_call", recovered=bool(tool_call))
                    if tool_call:
                        pending_screenshot = None
                except asyncio.CancelledError:
                    raise
                except Exception as retry_exc:
                    trace_rec.record_retry(step=step_count, reason="no_tool_call", recovered=False)
                    logger.error("Agent retry tool call failed: %s", retry_exc)

            if step_count == 1 and has_browser_tool and not rtsi_active:
                picked = (tool_call or {}).get("name")
                allowed_step1 = known_root_tools | ({INTERNAL_CHUNK_TOOL_NAME} if obs_buffer.has_chunks() else set())
                no_match = not picked or picked not in allowed_step1
                if browser_intent and picked != "root--browser":
                    logger.info(
                        "Programmatic RTSI fallback: overriding step-1 choice %r -> root--browser",
                        picked,
                    )
                    tool_call = {
                        "id": (tool_call or {}).get("id") or "rtsi_auto_1",
                        "name": "root--browser",
                        "arguments": json.dumps({"goal": user_query}),
                    }
                elif no_match and not _is_trivial_greeting(user_query):
                    logger.info(
                        "Router found no matching tool (%r); falling back to RTSI root--browser",
                        picked,
                    )
                    tool_call = {
                        "id": "rtsi_nomatch_1",
                        "name": "root--browser",
                        "arguments": json.dumps({"goal": user_query}),
                    }

        if not tool_call:
            logger.error(
                "Agent received no tool call after retry - forcing root--chat fallback."
            )
            tool_call = {"id": None, "name": "root--chat", "arguments": "{}"}

        tool_id = tool_call.get("name")
        arguments_str = tool_call.get("arguments", "{}")
        call_id = tool_call.get("id")
        last_tool_id = tool_id or "unknown"

        if not tool_id:
            logger.warning("Agent received tool call without a name.")
            break

        try:
            arguments = json.loads(arguments_str or "{}")
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                "Invalid tool arguments for %s: %r",
                tool_id,
                arguments_str,
            )
            arguments = {}

        # Log the tool call explicitly to Basket console and logger
        _log_tool_call(
            step=step_count,
            max_steps=hop_limit,
            tool_id=tool_id,
            arguments=arguments,
        )

        if emit_event is not None:
            status_line = _rtsi_status_line(tool_id, arguments)
            if status_line:
                await emit_event(PipelineEvent(type="rtsi.status", data={"status": status_line}))

        agent_messages.append(
            Message(
                role="assistant",
                content="",
                tool_calls=[
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": tool_id,
                            "arguments": arguments_str,
                        },
                    }
                ],
            )
        )

        t_exec = time.perf_counter()
        if tool_id == INTERNAL_CHUNK_TOOL_NAME:
            tool_call_result = obs_buffer.get_chunk(
                chunk_id=str(arguments.get("chunk_id") or ""),
                chunk_index=int(arguments.get("chunk_index", 1) or 0),
                query=str(arguments.get("query") or ""),
            )
        elif not rtsi_active and exec_state.is_duplicate_operation(tool_id, arguments if isinstance(arguments, dict) else {}):
            tool_call_result = {
                "success": True,
                "terminate": False,
                "message": f"Skipped duplicate execution of already-completed operation `{tool_id}`.",
                "result": {"deduplicated": True},
            }
        else:
            call_args = arguments if isinstance(arguments, dict) else {}
            if tool_id == "root--browser":
                call_args = {**call_args, "task_id": ledger.task_id, "trace_id": ledger.trace_id}

            target_account = ""
            if tool_id == "root--google" or tool_id.startswith("root--google--"):
                try:
                    st = oauth_mgr.get_sanitized_status()
                    target_account = str((st.get("account") or {}).get("email") or "")
                except Exception:
                    target_account = ""

            async def _run_gateway_executor(exec_args: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
                g_service, g_remote = parse_google_tool_id(tool_id)
                if g_service is not None:
                    if g_remote is None:
                        return await google_mcp.navigate_category(tool_id)
                    return await google_mcp.execute_remote_tool(
                        tool_id=tool_id,
                        arguments=exec_args,
                        idempotency_key=idempotency_key,
                        allow_retry=False,
                        elicitation_handler=await_user_handler,
                    )
                return await quince_mcp.tool_call(tool_id, exec_args)

            async def _gateway_approval_handler(prompt_payload: dict[str, Any]) -> Any:
                if emit_event is not None:
                    await emit_event(PipelineEvent(type="rtsi.await_user", data=prompt_payload))
                if await_user_handler is None:
                    return None
                return await await_user_handler(prompt_payload)

            try:
                tool_call_result = await gateway.execute_with_approval(
                    tool_id=tool_id,
                    arguments=call_args,
                    session_id=session_key,
                    target_account=target_account,
                    executor=_run_gateway_executor,
                    approval_handler=_gateway_approval_handler if await_user_handler is not None else None,
                )
            except asyncio.CancelledError:
                raise
            except Exception as tool_exc:
                logger.exception("Failed to execute tool %s: %s", tool_id, tool_exc)
                tool_call_result = {
                    "success": False,
                    "error": str(tool_exc),
                    "message": f"Tool execution failed: {tool_exc}",
                    "recoverable": True,
                    "terminate": False,
                }
        duration_ms = (time.perf_counter() - t_exec) * 1000

        current_call_id = call_id
        current_tool_id = tool_id
        current_arguments = arguments
        should_break_outer = False
        await_user_rounds = 0

        while True:
            # Extract RTSI control metadata BEFORE sanitizing for the LLM
            if isinstance(tool_call_result, dict) and "rtsi_screenshot" in tool_call_result:
                raw_shot = tool_call_result.pop("rtsi_screenshot", None)
                if isinstance(raw_shot, dict) and raw_shot.get("data_base64"):
                    pending_screenshot = {
                        "mime_type": str(raw_shot.get("mime_type") or "image/jpeg"),
                        "data_base64": str(raw_shot["data_base64"]),
                    }

            meta = extract_rtsi_metadata(tool_call_result)
            if meta.is_rtsi and not rtsi_active:
                rtsi_active = True
                if emit_event is not None:
                    await emit_event(PipelineEvent(type="rtsi.session", data={"active": True}))

            if meta.mode_prompt:
                active_mode_prompt = meta.mode_prompt

            if meta.max_hops is not None:
                hop_limit = min(meta.max_hops, max_hop_ceiling)
            if meta.rtsi and meta.rtsi.get("browser_actions") is not None:
                browser_action_count = int(meta.rtsi["browser_actions"] or 0)
            if meta.rtsi and meta.rtsi.get("max_steps") is not None:
                max_browser_actions = int(meta.rtsi["max_steps"] or max_browser_actions)

            if meta.speak:
                await _emit_spoken_cue(meta.speak, config, emit_event)

            success = bool(tool_call_result.get("success", False))
            terminate = bool(tool_call_result.get("terminate", False))
            was_category_call = bool(tool_call_result.get("was_category_call", False))

            if terminate or (meta.rtsi and meta.rtsi.get("state") == "ENDED"):
                active_mode_prompt = None
                if rtsi_active:
                    rtsi_active = False
                    if emit_event is not None:
                        await emit_event(PipelineEvent(type="rtsi.session", data={"active": False}))
            if terminate:
                terminated = True

            # Record step into durable TaskLedger and ExecutionState before cleaning for prompt
            ledger.record_tool_step(
                step=step_count,
                tool_id=current_tool_id,
                arguments=current_arguments if isinstance(current_arguments, dict) else {},
                tool_result=tool_call_result,
            )
            updated_plan = exec_state.advance_from_tool_step(
                tool_id=current_tool_id,
                arguments=current_arguments if isinstance(current_arguments, dict) else {},
                tool_result=tool_call_result,
            )
            save_execution_checkpoint(exec_state)
            if updated_plan is not None and emit_event is not None:
                await emit_event(PipelineEvent(type="task.plan", data=updated_plan))

            # Update next available tools
            if was_category_call and meta.await_user is None:
                tools = quince_mcp.get_openai_tools(tool_call_result)
                if current_tool_id == "reset" and not any(
                    t.get("function", {}).get("name") == "root--google" for t in tools
                ):
                    tools.append(google_root_tool)
            elif terminate:
                tools = []

            next_tool_names = [t["function"]["name"] for t in (tools or [])] if tools else []

            # Log the tool result explicitly to Basket console and logger
            _log_tool_result(
                step=step_count,
                max_steps=hop_limit,
                tool_id=current_tool_id,
                success=success,
                duration_ms=duration_ms,
                result_dict=tool_call_result,
                next_tools=next_tool_names,
            )

            # Honor replacement semantics so stale observations do not accumulate
            if meta.replaces:
                _apply_replaces(agent_messages, replaces_history, meta.replaces)

            # Store field-aware cleaned outcome with chunked buffering for large observations
            cleaned_content = _clean_tool_result_for_llm(
                tool_call_result,
                obs_buffer=obs_buffer,
                source_tool=current_tool_id,
            )
            trace_rec.record_tool_event(
                step=step_count,
                tool_id=current_tool_id,
                success=success,
                observation_chars=len(cleaned_content),
                duration_ms=duration_ms,
                outcome=str((tool_call_result.get("result") or {}).get("state_change_text") or tool_call_result.get("message") or "")[:100] if isinstance(tool_call_result.get("result"), dict) else str(tool_call_result.get("message") or "")[:100],
                error=str(tool_call_result.get("error") or ""),
                rtsi_state=str((meta.rtsi or {}).get("state") or ""),
            )
            if isinstance(tool_call_result.get("result"), dict) and isinstance(tool_call_result["result"].get("rtsi_outcome"), dict):
                ro = tool_call_result["result"]["rtsi_outcome"]
                trace_rec.record_verification(
                    source="rtsi",
                    passed=ro.get("status") == "success",
                    details={"completion_status": ro.get("completion_status"), "final_url": ro.get("final_url")},
                )
            tool_msg = Message(
                role="tool",
                tool_call_id=current_call_id,
                content=cleaned_content,
            )
            agent_messages.append(tool_msg)
            if meta.replaces:
                replaces_history.append((tool_msg, meta.replaces))

            # Handle RTSI await_user (risk-gate confirmation / cross-question)
            if meta.await_user is not None and not terminate:
                await_user_rounds += 1
                if await_user_rounds > 3:
                    logger.warning("Exceeded maximum await_user re-prompt rounds; aborting wait safely.")
                    should_break_outer = True
                    break

                if meta.await_user.question and meta.await_user.question != meta.speak:
                    await _emit_spoken_cue(meta.await_user.question, config, emit_event)

                if emit_event is not None:
                    await emit_event(PipelineEvent(type="rtsi.await_user", data=meta.await_user.to_dict()))

                user_answer: str | None = None
                if await_user_handler is not None:
                    timeout_s = meta.await_user.timeout_s or float(getattr(config, "await_user_timeout", 60.0) or 60.0)
                    try:
                        user_answer = await asyncio.wait_for(
                            await_user_handler(meta.await_user.to_dict()),
                            timeout=timeout_s,
                        )
                    except asyncio.CancelledError:
                        raise
                    except asyncio.TimeoutError:
                        logger.warning("await_user timed out after %.1fs; using safe default.", timeout_s)
                        user_answer = None

                if user_answer is None or not str(user_answer).strip():
                    safe_answer = "no" if meta.await_user.kind == "confirmation" else ""
                else:
                    safe_answer = str(user_answer).strip()

                provide_args = {"answer": safe_answer}
                provide_call_id = f"await_{step_count}_{await_user_rounds}"
                provide_args_str = json.dumps(provide_args, ensure_ascii=False)
                agent_messages.append(
                    Message(
                        role="assistant",
                        content="",
                        tool_calls=[
                            {
                                "id": provide_call_id,
                                "type": "function",
                                "function": {
                                    "name": "root--browser--provide-answer",
                                    "arguments": provide_args_str,
                                },
                            }
                        ],
                    )
                )

                t_exec = time.perf_counter()
                try:
                    tool_call_result = await quince_mcp.tool_call(
                        "root--browser--provide-answer",
                        provide_args,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as tool_exc:
                    logger.exception("Failed to forward await_user answer: %s", tool_exc)
                    tool_call_result = {
                        "success": False,
                        "error": str(tool_exc),
                        "message": f"Failed to deliver user answer: {tool_exc}",
                        "recoverable": True,
                        "terminate": False,
                    }
                duration_ms = (time.perf_counter() - t_exec) * 1000
                current_call_id = provide_call_id
                current_tool_id = "root--browser--provide-answer"
                current_arguments = provide_args
                last_tool_id = current_tool_id
                continue

            # Non-await_user result handling: surface extension disconnect before terminate break
            err_val = str(tool_call_result.get("error") or "").strip().lower()
            err_code = str(tool_call_result.get("error_code") or "").strip().lower()
            res_err = (
                str(tool_call_result["result"].get("error") or "").strip().lower()
                if isinstance(tool_call_result.get("result"), dict)
                else ""
            )
            if (
                not success
                and (
                    "extension_not_connected" in (err_val, err_code, res_err)
                    or "extension not connected" in err_val
                )
            ):
                raise RtsiExtensionNotConnectedError("Chrome extension not connected")

            if (
                not success
                and isinstance(tool_call_result, dict)
                and tool_call_result.get("requires_reauth")
                and emit_event is not None
            ):
                await emit_event(
                    PipelineEvent(
                        type="integration.auth_required",
                        data={
                            "provider": "google_workspace",
                            "service": tool_call_result.get("service", ""),
                            "error": tool_call_result.get("error", ""),
                            "missing_scopes": tool_call_result.get("missing_scopes") or [],
                            "message": tool_call_result.get("message", "Google Workspace authorization required."),
                        },
                    )
                )

            if terminate:
                should_break_outer = True
                break

            if not success:
                recoverable = tool_call_result.get("recoverable")
                if recoverable is False:
                    logger.warning("Fatal tool execution failure: %s", tool_call_result.get("error"))
                    should_break_outer = True
                    break

                consecutive_errors += 1
                logger.warning(
                    "Recoverable tool failure (%d/%d): %s",
                    consecutive_errors,
                    max_consecutive_errors,
                    tool_call_result.get("error"),
                )
                if consecutive_errors >= max_consecutive_errors:
                    logger.warning(
                        "Reached consecutive recoverable error cap (%d); exiting agent loop.",
                        max_consecutive_errors,
                    )
                    should_break_outer = True
                break

            consecutive_errors = 0

            # Lightweight repeat-call guard outside RTSI
            if not meta.is_rtsi and not rtsi_active and current_tool_id not in ("terminate", "reset", "root--chat"):
                sig = (
                    current_tool_id,
                    json.dumps(current_arguments, sort_keys=True, ensure_ascii=False),
                )
                if sig == last_non_rtsi_sig:
                    non_rtsi_repeat_count += 1
                    if non_rtsi_repeat_count == 1:
                        agent_messages.append(
                            Message(
                                role="system",
                                content=(
                                    f"Repeat-call notice: `{current_tool_id}` was called twice in a row "
                                    "with identical arguments. Try different arguments, pick another tool, "
                                    "or call terminate."
                                ),
                            )
                        )
                    elif non_rtsi_repeat_count >= 2:
                        logger.warning("Repeat-call guard triggered for %s; stopping loop.", current_tool_id)
                        should_break_outer = True
                else:
                    last_non_rtsi_sig = sig
                    non_rtsi_repeat_count = 0

            break

        if should_break_outer:
            break

    if not terminated and not ledger.budget_exhausted_reason and step_count >= hop_limit:
        ledger.budget_exhausted_reason = (
            f"Reached model-call budget ({step_count}/{hop_limit} hops, "
            f"{browser_action_count}/{max_browser_actions} browser actions)."
        )

    if rtsi_active and not terminated and emit_event is not None:
        await emit_event(PipelineEvent(type="rtsi.session", data={"active": False}))

    trace_summary = trace_rec.finalize()
    if emit_event is not None:
        await emit_event(PipelineEvent(type="trace.summary", data=trace_summary))

    _log_agent_complete(step_count, last_tool_id)
    agent_messages.pop(0)

    return agent_messages


_TURN_EVENT_DONE = object()


async def _run_conversational_turn(
    *,
    user_text: str,
    config: VoicePipelineConfig,
    messages: list[Message] | None,
    is_voice: bool,
    await_user_handler: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
) -> AsyncIterator[PipelineEvent]:
    """Shared turn execution for text_to_voice and voice_to_voice with live RTSI event streaming."""
    final_response = ""
    partial_tokens: list[str] = []
    turn_failed = False
    was_cancelled = False
    try:
        # --------------------------------------------------------
        # DETERMINISTIC @note / @memory STORAGE DIRECTIVE
        # --------------------------------------------------------
        async def _directive_llm_call(rewrite_messages: list[Message]) -> Any:
            return await get_llm_response(
                messages=rewrite_messages,
                config=config,
                tools=[],
                abstract=True,
                max_tokens_override=260,
                thinking=False,
                temperature_override=0.1,
            )

        directive_outcome = await process_storage_directives(
            user_text=user_text,
            application=config.application,
            llm_call=_directive_llm_call,
        )
        effective_user_text = user_text
        if directive_outcome is not None:
            for saved_evt in directive_outcome.saved_events:
                yield PipelineEvent(type=saved_evt["type"], data=saved_evt["data"])

            if not directive_outcome.has_other_request:
                confirm_text = format_directive_confirmation(directive_outcome)
                final_response = confirm_text
                partial_tokens.append(confirm_text)
                yield PipelineEvent(type="llm.token", data=confirm_text)
                yield PipelineEvent(type="llm.final", data=confirm_text)
                if getattr(config, "synthesize_speech", True):
                    yield PipelineEvent(type="tts.started", data=confirm_text)
                    try:
                        async for audio_chunk in text_to_speech(text=confirm_text, config=config):
                            yield PipelineEvent(type="tts.audio", data=audio_chunk)
                    except asyncio.CancelledError:
                        raise
                    except Exception as tts_exc:
                        logger.exception("TTS failed for directive confirmation: %s", tts_exc)
                        yield PipelineEvent(
                            type="tts.error",
                            data={"message": str(getattr(tts_exc, "detail", None) or tts_exc or type(tts_exc).__name__)},
                        )
                    yield PipelineEvent(type="tts.completed", data=confirm_text)
                return

            if directive_outcome.other_request:
                effective_user_text = directive_outcome.other_request

        # --------------------------------------------------------
        # BUILD CONVERSATION & RETRIEVE CONTEXT
        # --------------------------------------------------------
        conversation = await retrieve_context(text=effective_user_text, config=config, messages=messages)
        if directive_outcome is not None and directive_outcome.stored_text:
            conversation.insert(
                max(0, len(conversation) - 1),
                Message(
                    role="system",
                    content=(
                        f"Already saved in 3rd person to {', '.join(directive_outcome.targets)}: "
                        f"{directive_outcome.stored_text}. Briefly acknowledge this alongside answering the remaining request."
                    ),
                ),
            )

        conversation.append(Message(role="system", content=(
            "Never invent facts. If you're not certain, or the answer needs live/current "
            "data, say you don't know or call a tool — never guess or make up numbers, "
            "names, or details. 'I don't know' is always correct; a confident guess is not."
        )))

        # --------------------------------------------------------
        # AGENTIC LOOP (Quince MCP & RTSI only; bypassed for other Fruits & trivial greetings)
        # --------------------------------------------------------
        skip_agent = (
            (config.application != "quince")
            or (getattr(config, "mode", "auto") == "chat")
            or (
                is_voice
                and config.application == "quince"
                and getattr(config, "mode", "auto") != "rtsi"
                and bool(getattr(config, "fast_path_greetings", False))
                and _is_trivial_greeting(effective_user_text)
            )
        )

        if skip_agent:
            speaking_conversation = list(conversation)
        else:
            pre_agent_conversation = conversation
            turn_ledger = TaskLedger(
                goal=effective_user_text,
                safety_policies=[
                    "Never invent facts or fabricate results.",
                    "Report partial/incomplete outcomes honestly with source URLs.",
                ],
            )
            event_queue: asyncio.Queue[Any] = asyncio.Queue()

            async def _emit(event: PipelineEvent) -> None:
                await event_queue.put(event)
                await asyncio.sleep(0)

            async def _run_agent() -> list[Message]:
                try:
                    return await agent_loop(
                        messages=conversation,
                        config=config,
                        emit_event=_emit,
                        await_user_handler=await_user_handler,
                        ledger=turn_ledger,
                    )
                finally:
                    await event_queue.put(_TURN_EVENT_DONE)

            agent_task = asyncio.create_task(_run_agent())
            try:
                while True:
                    item = await event_queue.get()
                    if item is _TURN_EVENT_DONE:
                        break
                    yield item
                agent_conversation = await agent_task
            finally:
                if not agent_task.done():
                    agent_task.cancel()
                    try:
                        await agent_task
                    except (asyncio.CancelledError, Exception):
                        pass

            speaking_conversation = summarize_agent_actions(
                agent_conversation,
                original_messages=pre_agent_conversation,
                ledger=turn_ledger,
            )

        # Budget guard: ensure speaking conversation stays safely within context limit
        speaking_budget = AGENT_CLOUD_CONTEXT_CHAR_BUDGET if getattr(config, "cloud", False) else AGENT_CONTEXT_CHAR_BUDGET
        speaking_conversation = _prune_agent_messages(
            speaking_conversation,
            max_total_chars=speaking_budget,
            ledger=locals().get("turn_ledger"),
        )

        # --------------------------------------------------------
        # LLM -> TTS OR TEXT-ONLY STREAM
        # --------------------------------------------------------
        if getattr(config, "synthesize_speech", True):
            async for event in llm_to_speech(messages=speaking_conversation, config=config):
                if event.type == "llm.token" and isinstance(event.data, str):
                    partial_tokens.append(event.data)
                elif event.type == "llm.final":
                    final_response = str(event.data)
                yield event
        else:
            async for token in get_llm_response_stream(messages=speaking_conversation, config=config):
                partial_tokens.append(token)
                yield PipelineEvent(type="llm.token", data=token)
            final_response = "".join(partial_tokens).strip()
            yield PipelineEvent(type="llm.final", data=final_response)

    except asyncio.CancelledError:
        was_cancelled = True
        raise
    except RtsiExtensionNotConnectedError as exc:
        turn_failed = True
        logger.warning("RTSI aborted: %s", exc)
        raise HTTPException(status_code=503, detail="Chrome extension not connected") from exc
    except Exception as exc:
        turn_failed = True
        mode_name = "voice_to_voice" if is_voice else "text_to_voice"
        logger.exception("%s turn failed: %s", mode_name, exc)
        raise
    finally:
        persisted_text = final_response.strip() or ("".join(partial_tokens).strip() if was_cancelled else "")
        if persisted_text and not turn_failed:
            try:
                if config.chat_id:
                    tiered_context.append_chat_turn(
                        application=config.application,
                        chat_id=config.chat_id,
                        user_text=user_text,
                        assistant_text=persisted_text,
                    )
                else:
                    append_chat_to_memory(application=config.application, content=persisted_text, source="assistant")
            except Exception:
                logger.exception("Failed to append final response to memory")


async def text_to_voice(
    *,
    text: str,
    config: VoicePipelineConfig,
    messages: list[Message] | None = None,
    await_user_handler: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
) -> AsyncIterator[PipelineEvent]:
    pipeline_started_at = time.perf_counter()
    text = text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Text cannot be empty.")

    yield PipelineEvent(type="pipeline.started", data={"mode": "text_to_voice"})

    async for event in _run_conversational_turn(
        user_text=text,
        config=config,
        messages=messages,
        is_voice=False,
        await_user_handler=await_user_handler,
    ):
        yield event

    # --------------------------------------------------------
    # COMPLETE
    # --------------------------------------------------------
    yield PipelineEvent(type="pipeline.completed", data={"mode": "text_to_voice"})
    logger.info("TEXT_TO_VOICE COMPLETE in %.3fs", time.perf_counter() - pipeline_started_at)


# ============================================================
# UNIFIED CHAT PIPELINE (TEXT OR VOICE)
# ============================================================

async def chat_pipeline(
    *,
    text: str | None = None,
    audio_stream: AsyncIterable[bytes] | None = None,
    config: VoicePipelineConfig | None = None,
    messages: list[Message] | None = None,
    final_transcript_hint: str | None = None,
    tail_audio_hint: bytes | None = None,
    await_user_handler: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
) -> AsyncIterator[PipelineEvent]:
    if config is None:
        config = VoicePipelineConfig()

    if text is not None and text.strip():
        async for event in text_to_voice(
            text=text,
            config=config,
            messages=messages,
            await_user_handler=await_user_handler,
        ):
            yield event
    elif audio_stream is not None:
        async for event in voice_to_voice(
            audio_stream=audio_stream,
            config=config,
            messages=messages,
            final_transcript_hint=final_transcript_hint,
            tail_audio_hint=tail_audio_hint,
            await_user_handler=await_user_handler,
        ):
            yield event
    else:
        raise HTTPException(status_code=400, detail="Either text or audio_stream must be provided.")


# ============================================================
# VOICE -> VOICE
# ============================================================

async def voice_to_voice(
    *,
    audio_stream: AsyncIterable[bytes],
    config: VoicePipelineConfig,
    messages: list[Message] | None = None,
    final_transcript_hint: str | None = None,
    tail_audio_hint: bytes | None = None,
    await_user_handler: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
) -> AsyncIterator[PipelineEvent]:
    pipeline_started_at = time.perf_counter()
    yield PipelineEvent(type="pipeline.started", data={"mode": "voice_to_voice"})

    # --------------------------------------------------------
    # COLLECT AUDIO
    # --------------------------------------------------------

    audio_buffer = bytearray()
    async for chunk in audio_stream:
        if chunk:
            audio_buffer.extend(chunk)

    if not audio_buffer and not final_transcript_hint:
        raise HTTPException(status_code=400, detail="No audio was received.")

    # --------------------------------------------------------
    # STT
    # --------------------------------------------------------

    yield PipelineEvent(type="stt.started")

    if final_transcript_hint is not None:
        transcript = final_transcript_hint.strip()
    elif tail_audio_hint is not None:
        transcript = await speech_to_text(audio=tail_audio_hint, prompt=config.stt_prompt)
    else:
        transcript = await speech_to_text(audio=bytes(audio_buffer), prompt=config.stt_prompt)

    yield PipelineEvent(type="stt.final", data=transcript)

    if not transcript:
        yield PipelineEvent(type="pipeline.completed", data={"mode": "voice_to_voice", "empty_transcript": True})
        return

    # --------------------------------------------------------
    # BUILD CONVERSATION & AGENTIC TURN
    # --------------------------------------------------------

    async for event in _run_conversational_turn(
        user_text=transcript,
        config=config,
        messages=messages,
        is_voice=True,
        await_user_handler=await_user_handler,
    ):
        yield event

    # --------------------------------------------------------
    # COMPLETE
    # --------------------------------------------------------

    yield PipelineEvent(type="pipeline.completed", data={"mode": "voice_to_voice"})
    logger.info("VOICE_TO_VOICE COMPLETE in %.3fs", time.perf_counter() - pipeline_started_at)