from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from starlette.websockets import WebSocketState

from src.clients.quince_mcp import quince_mcp
from src.core.configs import STT_HOST, STT_PORT, WS_PATH
from src.jobs.refresh_session_job import clear_session
from src.schemas.VoiceSchema import VoiceStartRequest, TextInputRequest
from src.services.chat.chat_pipeline import PipelineEvent, VoicePipelineConfig, voice_to_voice, text_to_voice
from src.services.session.session import create_session
from src.clients.llama_stt import (
    LlamaRealtimeSession,
    STREAM_SAMPLE_RATE,
    STREAM_SAMPLE_WIDTH,
    resolve_stt_prompt,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _format_error_message(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    msg = str(exc).strip()
    return msg or type(exc).__name__


class VoiceSession:
    def __init__(self, websocket: WebSocket) -> None:
        self.ws = websocket
        self.started = False
        self._starting = False
        self.application: str | None = "quince"
        self.session_chat_id: str | None = None
        self.voice_config: VoiceStartRequest | None = None
        self.audio_buffer = bytearray()
        self._prestart_buffer = bytearray()
        self.last_partial_text = ""
        self.final_transcript = ""
        self.stt_session: LlamaRealtimeSession | None = None
        self.send_lock = asyncio.Lock()

        # Non-blocking turn execution & mid-turn await_user coordination
        self.active_turn_task: asyncio.Task[None] | None = None
        self._await_user_stt_task: asyncio.Task[None] | None = None
        self._active_turn_id: int = 0
        self._await_user_future: asyncio.Future[str | None] | None = None
        self._await_user_meta: dict[str, Any] | None = None
        self._mcp_session_active: bool = False

    def _json_event(self, event: PipelineEvent) -> dict[str, Any]:
        return {"type": event.type, "data": event.data}

    def is_awaiting_user(self) -> bool:
        return self._await_user_future is not None and not self._await_user_future.done()

    def resolve_await_user(self, answer: str | None) -> bool:
        fut = self._await_user_future
        if fut is not None and not fut.done():
            fut.set_result(answer)
            return True
        return False

    async def _await_user_response(self, payload: dict[str, Any]) -> str | None:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str | None] = loop.create_future()
        self._await_user_future = future
        self._await_user_meta = payload
        try:
            return await future
        finally:
            if self._await_user_future is future:
                self._await_user_future = None
                self._await_user_meta = None

    async def _terminate_active_mcp_if_needed(self) -> None:
        mcp_active = self._mcp_session_active or (
            self.application == "quince" and getattr(quince_mcp, "session_active", False)
        )
        if not mcp_active:
            return
        self._mcp_session_active = False
        try:
            await asyncio.wait_for(quince_mcp.tool_call("terminate"), timeout=5.0)
        except Exception:
            logger.warning(
                "Failed to invoke navigate('terminate') on Quince MCP during cleanup",
                exc_info=True,
            )

    async def _cancel_active_turn(self) -> bool:
        had_active = False

        if self._await_user_future is not None and not self._await_user_future.done():
            self._await_user_future.cancel()

        stt_task = self._await_user_stt_task
        if stt_task is not None and not stt_task.done():
            had_active = True
            stt_task.cancel()
            try:
                await stt_task
            except (asyncio.CancelledError, Exception):
                pass
        self._await_user_stt_task = None

        task = self.active_turn_task
        if task is not None and not task.done():
            had_active = True
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.active_turn_task = None
        return had_active

    # I/O helpers

    def require_config(self) -> VoiceStartRequest:
        if self.voice_config is None:
            raise RuntimeError("Voice stream has not been started.")
        return self.voice_config

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.application is not None:
            payload = {"application": self.application, **payload}

        async with self.send_lock:
            if getattr(self.ws, "client_state", None) == WebSocketState.DISCONNECTED:
                return
            try:
                await self.ws.send_json(payload)
            except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError):
                logger.debug("Skipping send_json on closed WebSocket: type=%r", payload.get("type"))

    async def send_error(self, code: str, message: str) -> None:
        short_msg = (message or "").strip() or code
        logger.error("WS ERROR code=%s message=%s", code, short_msg)
        await self.send_json({
            "type": "error",
            "code": code,
            "message": short_msg,
            "data": {
                "code": code,
                "message": short_msg,
            },
        })

    # Qwen3-ASR / llama.cpp

    async def _start_stt(self, prompt: str | None) -> None:
        cfg = self.require_config()
        effective_prompt = resolve_stt_prompt(prompt, application=self.application or cfg.application)
        session = LlamaRealtimeSession(
            host=STT_HOST,
            port=STT_PORT,
            sample_rate=cfg.sample_rate,
            language="en",
            prompt=effective_prompt,
        )

        await session.connect()
        self.stt_session = session

    async def _stop_stt_session(
        self,
        session: LlamaRealtimeSession | None,
        *,
        commit: bool,
        has_audio: bool,
        fallback_transcript: str = "",
    ) -> str:
        if session is None:
            return fallback_transcript.strip()

        try:
            if commit and has_audio:
                await session.commit()
                transcript = await session.wait_for_final()
                return transcript.strip()
            return fallback_transcript.strip()
        finally:
            await session.close()

    async def _stop_stt(self, *, commit: bool) -> str:
        session = self.stt_session
        self.stt_session = None
        transcript = await self._stop_stt_session(
            session,
            commit=commit,
            has_audio=bool(self.audio_buffer),
            fallback_transcript=self.final_transcript,
        )
        if transcript:
            self.final_transcript = transcript
        return transcript

    async def _dispatch_pipeline_event(
        self,
        event: PipelineEvent,
        counters: dict[str, int],
    ) -> None:
        if event.type == "rtsi.session":
            if isinstance(event.data, dict):
                self._mcp_session_active = bool(event.data.get("active"))
            return

        if event.type == "tts.audio":
            audio = event.data
            if audio is None:
                logger.warning("TTS audio event contained no data.")
                return
            try:
                audio_bytes = bytes(audio)
            except Exception:
                logger.exception(
                    "Could not normalize TTS audio event: type=%s",
                    type(audio).__name__,
                )
                return
            if not audio_bytes:
                return

            counters["tts_chunks"] += 1
            counters["tts_bytes"] += len(audio_bytes)
            async with self.send_lock:
                if getattr(self.ws, "client_state", None) == WebSocketState.DISCONNECTED:
                    return
                try:
                    await self.ws.send_bytes(audio_bytes)
                except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError):
                    logger.debug("Skipping send_bytes on closed WebSocket")
            return

        await self.send_json(self._json_event(event))

    # Full pipeline

    def _build_voice_pipeline_config(self, cfg: VoiceStartRequest) -> VoicePipelineConfig:
        app = self.application or cfg.application or "quince"
        return VoicePipelineConfig(
            application=app,
            chat_id=cfg.chat_id or self.session_chat_id,
            retrieve_chat=cfg.retrieve_chat,
            retrieve_notes=cfg.retrieve_notes,
            stt_prompt=cfg.prompt,
            system_prompt=cfg.llm.system_prompt,
            model=cfg.llm.model,
            temperature=cfg.llm.temperature,
            top_p=cfg.llm.top_p,
            max_tokens=cfg.llm.max_tokens,
            stop=cfg.llm.stop,
            seed=cfg.llm.seed,
            abstracted=cfg.llm.abstracted,
            voice=cfg.tts.voice,
            tts_temperature=cfg.tts.temperature,
            rag_top_k=cfg.rag_top_k,
            rag_metadata_filter=cfg.rag_metadata_filter,
            rag_use_reranker=cfg.rag_use_reranker,
            fast_path_greetings=(app == "quince"),
            mode=cfg.mode,
            cloud=cfg.cloud,
            synthesize_speech=cfg.synthesize_speech,
        )

    def _build_text_pipeline_config(self, req: TextInputRequest) -> VoicePipelineConfig:
        app = self.application or req.application or "quince"
        return VoicePipelineConfig(
            application=app,
            chat_id=req.chat_id or self.session_chat_id,
            retrieve_chat=req.retrieve_chat,
            retrieve_notes=req.retrieve_notes,
            system_prompt=req.llm.system_prompt if req.llm else None,
            model=req.llm.model if req.llm else None,
            temperature=req.llm.temperature if req.llm else 0.7,
            top_p=req.llm.top_p if req.llm else 1.0,
            max_tokens=req.llm.max_tokens if req.llm else None,
            stop=req.llm.stop if req.llm else None,
            seed=req.llm.seed if req.llm else None,
            abstracted=req.llm.abstracted if req.llm else True,
            voice=req.tts.voice if req.tts else "jane",
            tts_temperature=req.tts.temperature if req.tts else 0.5,
            synthesize_speech=req.synthesize_speech,
            rag_top_k=req.rag_top_k,
            rag_metadata_filter=req.rag_metadata_filter,
            rag_use_reranker=req.rag_use_reranker,
            mode=req.mode,
            cloud=req.cloud,
        )

    async def run_pipeline(
        self,
        final_transcript: str | None,
        *,
        cfg: VoiceStartRequest | None = None,
        audio_bytes: bytes | None = None,
    ) -> None:
        cfg = cfg or self.require_config()
        raw_audio = bytes(self.audio_buffer) if audio_bytes is None else audio_bytes
        started_at = time.perf_counter()

        logger.info(
            "WS PIPELINE: application=%r audio_bytes=%d final_stt=%s",
            self.application,
            len(raw_audio),
            "qwen3-asr-full-buffer" if final_transcript else "fallback-full-buffer",
        )

        async def audio_source():
            if raw_audio:
                yield raw_audio

        pipeline_config = self._build_voice_pipeline_config(cfg)
        counters = {"events": 0, "tts_chunks": 0, "tts_bytes": 0}

        try:
            async for event in voice_to_voice(
                audio_stream=audio_source(),
                config=pipeline_config,
                messages=list(cfg.llm.messages),
                final_transcript_hint=final_transcript,
                await_user_handler=self._await_user_response,
            ):
                counters["events"] += 1
                await self._dispatch_pipeline_event(event, counters)

        except asyncio.CancelledError:
            logger.warning(
                "WS PIPELINE cancelled after %.3fs",
                time.perf_counter() - started_at,
            )
            raise
        except Exception:
            logger.exception(
                "WS PIPELINE failed after %.3fs",
                time.perf_counter() - started_at,
            )
            raise

        logger.info(
            "WS PIPELINE complete in %.3fs: events=%d tts_chunks=%d tts_bytes=%d",
            time.perf_counter() - started_at,
            counters["events"],
            counters["tts_chunks"],
            counters["tts_bytes"],
        )

    async def _run_voice_turn(
        self,
        turn_id: int,
        cfg: VoiceStartRequest,
        audio_bytes: bytes,
        stt_session: LlamaRealtimeSession | None,
        final_transcript_hint: str,
    ) -> None:
        pipeline_started_at = time.perf_counter()
        cancelled = False
        try:
            final_transcript = await self._stop_stt_session(
                stt_session,
                commit=True,
                has_audio=bool(audio_bytes),
                fallback_transcript=final_transcript_hint,
            )

            if final_transcript:
                logger.info(
                    "Qwen3-ASR FINAL STT transcript=%r",
                    final_transcript,
                )

            await self.run_pipeline(
                final_transcript or None,
                cfg=cfg,
                audio_bytes=audio_bytes,
            )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            logger.exception("VOICE PIPELINE failed")
            await self.send_error("pipeline_failed", _format_error_message(exc))
        else:
            logger.info(
                "VOICE PIPELINE finished after %.3fs",
                time.perf_counter() - pipeline_started_at,
            )
        finally:
            if cancelled:
                await self._terminate_active_mcp_if_needed()
            if self._active_turn_id == turn_id:
                self.active_turn_task = None
                self._mcp_session_active = False

    async def _complete_await_user_voice(
        self,
        stt_session: LlamaRealtimeSession | None,
        audio_bytes: bytes,
        final_transcript_hint: str,
    ) -> None:
        try:
            transcript = await self._stop_stt_session(
                stt_session,
                commit=True,
                has_audio=bool(audio_bytes),
                fallback_transcript=final_transcript_hint,
            )
            if transcript:
                await self.send_json({"type": "stt.final", "data": transcript})
            self.resolve_await_user(transcript)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("STT failed while resolving await_user voice answer")
            await self.send_error("stt_failed", str(exc))
            self.resolve_await_user("")

    async def _run_text_turn(self, turn_id: int, req: TextInputRequest) -> None:
        pipeline_config = self._build_text_pipeline_config(req)
        messages = list(req.llm.messages) if req.llm and req.llm.messages else []
        pipeline_started_at = time.perf_counter()
        cancelled = False

        try:
            await self.send_json({"type": "started", "mode": "text", "data": {"mode": "text"}})
            await self.send_json({"type": "stt.final", "data": req.text})

            counters = {"events": 0, "tts_chunks": 0, "tts_bytes": 0}

            async for event in text_to_voice(
                text=req.text,
                config=pipeline_config,
                messages=messages,
                await_user_handler=self._await_user_response,
            ):
                counters["events"] += 1
                await self._dispatch_pipeline_event(event, counters)

            logger.info(
                "TEXT PIPELINE finished after %.3fs: events=%d tts_chunks=%d tts_bytes=%d",
                time.perf_counter() - pipeline_started_at,
                counters["events"],
                counters["tts_chunks"],
                counters["tts_bytes"],
            )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            logger.exception("TEXT PIPELINE failed")
            await self.send_error("pipeline_failed", _format_error_message(exc))
        finally:
            if cancelled:
                await self._terminate_active_mcp_if_needed()
            if self._active_turn_id == turn_id:
                self.active_turn_task = None
                self._mcp_session_active = False

    # Control-message handlers

    async def handle_start(self, payload: dict[str, Any]) -> None:
        if self.started or self._starting:
            await self.send_error(
                "already_started",
                "Voice stream is already started.",
            )
            return

        # Barge-in: if a prior turn is running (and not waiting for await_user), cancel it
        if (
            self.active_turn_task is not None
            and not self.active_turn_task.done()
            and not self.is_awaiting_user()
        ):
            logger.info("Barge-in START: cancelling active turn before starting new recording")
            await self._cancel_active_turn()

        try:
            request = VoiceStartRequest.model_validate(payload)
        except Exception as exc:
            logger.exception("START validation failed")
            await self.send_error("invalid_start", str(exc))
            return

        if request.sample_rate != STREAM_SAMPLE_RATE:
            await self.send_error(
                "unsupported_sample_rate",
                "Basket requires 16,000 Hz PCM16 mono input audio.",
            )
            return

        if self.application is not None and request.application != self.application:
            logger.error(
                "START rejected: application mismatch existing=%r requested=%r",
                self.application,
                request.application,
            )
            await self.send_error(
                "application_mismatch",
                "Application cannot change during a WebSocket connection.",
            )
            return

        if self.application is None:
            self.application = request.application

        self.voice_config = request
        self.audio_buffer.clear()
        self._prestart_buffer.clear()
        self.last_partial_text = ""
        self.final_transcript = ""
        self._starting = True

        try:
            await self._start_stt(request.prompt)
        except Exception as exc:
            logger.exception("Qwen3-ASR START failed")
            await self.send_error("stt_unavailable", str(exc))
            self.voice_config = None
            self._prestart_buffer.clear()
            return
        finally:
            self._starting = False

        # Cancel might have cleared voice_config while awaiting _start_stt()
        if self.voice_config is None:
            self._prestart_buffer.clear()
            await self._stop_stt(commit=False)
            return

        self.started = True

        # Flush any early mic frames that arrived while STT session was connecting
        if self._prestart_buffer:
            early = bytes(self._prestart_buffer)
            self._prestart_buffer.clear()
            self.audio_buffer.extend(early)
            if self.stt_session is not None:
                await self.stt_session.send_audio(early)

        logger.info(
            "START accepted: application=%r llm_model=%r stt_model=qwen3-asr-0.6b",
            self.application,
            request.llm.model,
        )

        await self.send_json({
            "type": "started",
            "mode": "voice_to_voice",
            "data": {
                "mode": "voice_to_voice",
                "stream": request.stream,
                "sample_rate": request.sample_rate,
            },
        })

    async def handle_stop(self) -> None:
        if not self.started and not self._starting:
            await self.send_error(
                "not_started",
                "Voice stream has not been started.",
            )
            return

        self.started = False
        self._starting = False

        if self.is_awaiting_user():
            if not self.audio_buffer:
                logger.warning("STOP received for await_user with no audio")
                await self._stop_stt(commit=False)
                self._reset_turn_state()
                self.resolve_await_user("")
                return

            audio_bytes = bytes(self.audio_buffer)
            stt_session = self.stt_session
            self.stt_session = None
            final_hint = self.final_transcript.strip()
            self._reset_turn_state()
            self._await_user_stt_task = asyncio.create_task(
                self._complete_await_user_voice(stt_session, audio_bytes, final_hint)
            )
            return

        if not self.audio_buffer:
            logger.warning("STOP received with no audio")
            await self._stop_stt(commit=False)
            await self.send_json({"type": "stt.final", "data": ""})
            await self.send_json({
                "type": "pipeline.completed",
                "data": {"mode": "voice_to_voice", "empty_transcript": True},
            })
            self._reset_turn_state()
            return

        cfg = self.require_config()
        audio_bytes = bytes(self.audio_buffer)
        stt_session = self.stt_session
        self.stt_session = None
        final_hint = self.final_transcript.strip()
        self._reset_turn_state()

        self._active_turn_id += 1
        turn_id = self._active_turn_id
        self.active_turn_task = asyncio.create_task(
            self._run_voice_turn(turn_id, cfg, audio_bytes, stt_session, final_hint)
        )

    async def handle_ping(self) -> None:
        await self.send_json({"type": "pong"})

    async def handle_cancel(self) -> None:
        self.started = False
        self._starting = False
        session = self.stt_session

        if session is not None:
            try:
                await session.clear()
            except Exception:
                logger.exception(
                    "Failed to clear Qwen3-ASR buffer during cancellation"
                )

        await self._stop_stt(commit=False)
        await self._cancel_active_turn()
        self._reset_turn_state()
        await self.send_json({"type": "cancelled"})

    def _reset_turn_state(self) -> None:
        self.audio_buffer.clear()
        self._prestart_buffer.clear()
        self.last_partial_text = ""
        self.final_transcript = ""
        self.voice_config = None

    async def handle_audio_frame(self, audio: bytes) -> None:
        if not self.started and not self._starting:
            await self.send_error(
                "stream_not_started",
                "Send a start message before audio.",
            )
            return

        if not audio:
            return

        if len(audio) % STREAM_SAMPLE_WIDTH != 0:
            await self.send_error(
                "invalid_audio",
                "PCM16 audio must contain an even number of bytes.",
            )
            return

        if self._starting and not self.started:
            self._prestart_buffer.extend(audio)
            return

        self.audio_buffer.extend(audio)
        session = self.stt_session

        if session is None:
            await self.send_error(
                "stt_unavailable",
                "Qwen3-ASR session is not available.",
            )
            return

        await session.send_audio(audio)

    async def handle_text_input(self, payload: dict[str, Any]) -> None:
        try:
            req = TextInputRequest.model_validate(payload)
        except Exception as exc:
            logger.exception("TEXT_INPUT validation failed")
            await self.send_error("invalid_text_input", str(exc))
            return

        if self.application is not None and req.application != self.application:
            logger.error(
                "TEXT_INPUT rejected: application mismatch existing=%r requested=%r",
                self.application,
                req.application,
            )
            await self.send_error(
                "application_mismatch",
                "Application cannot change during a WebSocket connection.",
            )
            return

        if self.application is None:
            self.application = req.application

        if self.is_awaiting_user():
            await self.send_json({"type": "stt.final", "data": req.text})
            self.resolve_await_user(req.text)
            return

        # Barge-in: cancel any in-flight turn before starting the new text turn
        if self.active_turn_task is not None and not self.active_turn_task.done():
            logger.info("Barge-in TEXT_INPUT: cancelling active turn")
            await self._cancel_active_turn()

        self._active_turn_id += 1
        turn_id = self._active_turn_id
        self.active_turn_task = asyncio.create_task(self._run_text_turn(turn_id, req))

    async def handle_await_user_answer(self, payload: dict[str, Any]) -> None:
        raw_answer = payload.get("answer")
        if raw_answer is None:
            raw_answer = payload.get("text")
        answer = str(raw_answer or "").strip()
        action_id = payload.get("action_id")
        approval_token = payload.get("approval_token")

        if self.is_awaiting_user():
            if answer:
                await self.send_json({"type": "stt.final", "data": answer})
            if action_id or approval_token:
                self.resolve_await_user({
                    "decision": answer,
                    "action_id": str(action_id or ""),
                    "approval_token": str(approval_token or ""),
                })
            else:
                self.resolve_await_user(answer)
        else:
            await self.send_error(
                "not_awaiting_user",
                "No pending await_user prompt is active.",
            )

    async def handle_control_message(self, text: str) -> None:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            logger.exception("WS JSON decode failed")
            await self.send_error(
                "invalid_json",
                "Control message must contain valid JSON.",
            )
            return

        if not isinstance(payload, dict):
            await self.send_error(
                "invalid_message",
                "Control message must be a JSON object.",
            )
            return

        message_type = payload.get("type")

        if message_type == "start":
            await self.handle_start(payload)
        elif message_type == "stop":
            await self.handle_stop()
        elif message_type in ("text", "text_input"):
            await self.handle_text_input(payload)
        elif message_type in ("await_user_response", "user_answer"):
            await self.handle_await_user_answer(payload)
        elif message_type == "ping":
            await self.handle_ping()
        elif message_type == "cancel":
            await self.handle_cancel()
        else:
            logger.error("Unknown WS message type: %r", message_type)
            await self.send_error(
                "unknown_message_type",
                f"Unknown message type: {message_type!r}",
            )

    async def send_ready(self) -> None:
        await self.send_json({
            "type": "ready",
            "protocol": "basket-voice-v1",
            "transport": "websocket",
            "text_input": True,
            "audio_input": {
                "encoding": "pcm_s16le",
                "sample_rate": STREAM_SAMPLE_RATE,
                "channels": 1,
            },
            "audio_output": {
                "encoding": "pcm_s16le",
                "sample_rate": 24_000,
                "channels": 1,
            },
        })

    async def cleanup(self) -> None:
        self.started = False
        self._starting = False
        await self._cancel_active_turn()
        await self._stop_stt(commit=False)
        self._reset_turn_state()


@router.websocket(WS_PATH)
async def stt_stream(websocket: WebSocket) -> None:
    await websocket.accept()
    session = VoiceSession(websocket)

    logger.info("VOICE WS CONNECTED: client=%s", websocket.client)

    try:
        await clear_session()
    except Exception as exc:
        logger.warning("clear_session skipped during WS connect: %s", exc)

    # Defer MongoDB chat document creation until a turn produces a saved response.
    session.session_chat_id = None

    bridge_probe_task: asyncio.Task[None] | None = None
    try:
        await session.send_ready()
        if session.application == "quince":
            async def _push_bridge_status() -> None:
                try:
                    bridge_status = await asyncio.wait_for(quince_mcp.get_bridge_status(), timeout=2.5)
                    await session.send_json({
                        "type": "rtsi.bridge_status",
                        "data": {"connected": bool(bridge_status.get("connected", False))},
                    })
                except Exception:
                    pass

            bridge_probe_task = asyncio.create_task(_push_bridge_status())

        while True:
            message = await websocket.receive()

            if message.get("type") == "websocket.disconnect":
                logger.info(
                    "VOICE WS DISCONNECTED: client=%s",
                    websocket.client,
                )
                break

            audio = message.get("bytes")

            if audio is not None:
                await session.handle_audio_frame(audio)
                continue

            text = message.get("text")

            if text is None:
                await session.send_error(
                    "invalid_message",
                    "Expected JSON control message or binary audio.",
                )
                continue

            await session.handle_control_message(text)

    except WebSocketDisconnect:
        logger.info(
            "VOICE WS DISCONNECTED: client=%s application=%r",
            websocket.client,
            session.application,
        )

    except Exception:
        logger.exception("UNHANDLED VOICE WS ERROR")

        try:
            await websocket.close(
                code=status.WS_1011_INTERNAL_ERROR,
                reason="Internal server error",
            )
        except Exception:
            pass

    finally:
        if bridge_probe_task is not None and not bridge_probe_task.done():
            bridge_probe_task.cancel()
        await session.cleanup()
        logger.info(
            "VOICE WS SESSION CLOSED: client=%s application=%r",
            websocket.client,
            session.application,
        )