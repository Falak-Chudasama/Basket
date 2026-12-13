from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from src.services.chat.chat_pipeline import PipelineEvent
from src.socket import ws as ws_mod


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent_json: list[dict[str, Any]] = []
        self.sent_bytes: list[bytes] = []
        self.client = ("127.0.0.1", 55555)

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.sent_json.append(payload)

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)


@pytest.mark.asyncio
async def test_ws_mid_turn_cancel_interrupts_task_and_terminates_mcp(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "quince"
    session.session_chat_id = "quince:chat:99"

    turn_started = asyncio.Event()
    turn_cancelled = asyncio.Event()
    mcp_calls: list[str] = []

    class FakeMCP:
        session_active = True

        async def tool_call(self, tool_id: str, arguments=None):
            mcp_calls.append(tool_id)
            return {"success": True, "terminate": True}

    async def slow_text_to_voice(*, text, config, messages=None, await_user_handler=None):
        assert config.chat_id == "quince:chat:99"
        assert config.retrieve_chat is True
        assert config.retrieve_notes is True
        yield PipelineEvent(type="rtsi.session", data={"active": True})
        yield PipelineEvent(type="rtsi.speak", data="On it.")
        turn_started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            turn_cancelled.set()
            raise

    monkeypatch.setattr(ws_mod, "quince_mcp", FakeMCP())
    monkeypatch.setattr(ws_mod, "text_to_voice", slow_text_to_voice)

    await session.handle_control_message(json.dumps({
        "type": "text_input",
        "application": "quince",
        "text": "open gmail and send an email",
    }))

    await asyncio.wait_for(turn_started.wait(), timeout=1.0)
    assert session.active_turn_task is not None
    assert not session.active_turn_task.done()

    # Cancel arrives immediately without waiting 10s
    await asyncio.wait_for(
        session.handle_control_message(json.dumps({"type": "cancel"})),
        timeout=1.0,
    )

    assert turn_cancelled.is_set()
    assert mcp_calls == ["terminate"]
    assert any(m.get("type") == "cancelled" for m in fake_ws.sent_json)


@pytest.mark.asyncio
async def test_ws_cancel_non_mcp_turn_does_not_call_quince_terminate(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "cherry"

    turn_started = asyncio.Event()
    mcp_calls: list[str] = []

    class FakeMCP:
        session_active = False

        async def tool_call(self, tool_id: str, arguments=None):
            mcp_calls.append(tool_id)
            return {"success": True}

    async def slow_cherry_turn(*, text, config, messages=None, await_user_handler=None):
        turn_started.set()
        await asyncio.sleep(10.0)
        yield PipelineEvent(type="llm.final", data="ok")

    monkeypatch.setattr(ws_mod, "quince_mcp", FakeMCP())
    monkeypatch.setattr(ws_mod, "text_to_voice", slow_cherry_turn)

    await session.handle_control_message(json.dumps({
        "type": "text_input",
        "application": "cherry",
        "text": "summarize my notes",
    }))
    await asyncio.wait_for(turn_started.wait(), timeout=1.0)

    await session.handle_control_message(json.dumps({"type": "cancel"}))

    assert mcp_calls == []
    assert any(m.get("type") == "cancelled" for m in fake_ws.sent_json)


@pytest.mark.asyncio
async def test_ws_routes_mid_turn_answer_to_await_user_slot(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "quince"

    awaiting = asyncio.Event()
    received_answers: list[str | None] = []

    async def fake_text_to_voice(*, text, config, messages=None, await_user_handler=None):
        yield PipelineEvent(type="rtsi.session", data={"active": True})
        yield PipelineEvent(
            type="rtsi.await_user",
            data={"kind": "confirmation", "question": "Should I proceed?", "timeout_s": 10},
        )
        awaiting.set()
        ans = await await_user_handler({"kind": "confirmation", "question": "Should I proceed?", "timeout_s": 10})
        received_answers.append(ans)
        yield PipelineEvent(type="llm.final", data=f"Confirmed with {ans}")
        yield PipelineEvent(type="pipeline.completed", data={"mode": "text_to_voice"})

    monkeypatch.setattr(ws_mod, "text_to_voice", fake_text_to_voice)

    await session.handle_control_message(json.dumps({
        "type": "text_input",
        "application": "quince",
        "text": "submit order",
    }))
    await asyncio.wait_for(awaiting.wait(), timeout=1.0)
    assert session.is_awaiting_user()

    first_task = session.active_turn_task

    # Incoming text_input while awaiting_user must route to the pending future, NOT start a competing turn
    await session.handle_control_message(json.dumps({
        "type": "text_input",
        "application": "quince",
        "text": "yes",
    }))

    await asyncio.wait_for(first_task, timeout=1.0)
    assert received_answers == ["yes"]
    assert any(
        m.get("type") == "llm.final" and m.get("data") == "Confirmed with yes"
        for m in fake_ws.sent_json
    )


@pytest.mark.asyncio
async def test_ws_voice_wires_chat_id_and_rag_flags(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "quince"
    session.session_chat_id = "quince:chat:default"

    captured_configs: list[Any] = []

    class FakeSTT:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            pass

        async def send_audio(self, data: bytes):
            pass

        async def commit(self):
            pass

        async def wait_for_final(self):
            return "what did I ask earlier"

        async def close(self):
            pass

    async def fake_voice_to_voice(*, audio_stream, config, messages=None, final_transcript_hint=None, await_user_handler=None):
        captured_configs.append(config)
        yield PipelineEvent(type="pipeline.completed", data={"mode": "voice_to_voice"})

    monkeypatch.setattr(ws_mod, "LlamaRealtimeSession", FakeSTT)
    monkeypatch.setattr(ws_mod, "voice_to_voice", fake_voice_to_voice)

    await session.handle_control_message(json.dumps({
        "type": "start",
        "application": "quince",
        "chat_id": "quince:chat:777",
        "retrieve_chat": True,
        "retrieve_notes": False,
        "rag_top_k": 6,
    }))
    await session.handle_audio_frame(b"\x00\x00" * 16)
    await session.handle_control_message(json.dumps({"type": "stop"}))

    assert session.active_turn_task is not None
    await asyncio.wait_for(session.active_turn_task, timeout=1.0)

    assert len(captured_configs) == 1
    cfg = captured_configs[0]
    assert cfg.chat_id == "quince:chat:777"
    assert cfg.retrieve_chat is True
    assert cfg.retrieve_notes is False
    assert cfg.rag_top_k == 6
    assert cfg.fast_path_greetings is True


@pytest.mark.asyncio
async def test_ws_routes_mid_turn_voice_answer_to_await_user_slot(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "quince"

    awaiting = asyncio.Event()
    received_answers: list[str | None] = []

    class FakeSTT:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            pass

        async def send_audio(self, data: bytes):
            pass

        async def commit(self):
            pass

        async def wait_for_final(self):
            return "yes go ahead"

        async def close(self):
            pass

    async def fake_text_to_voice(*, text, config, messages=None, await_user_handler=None):
        yield PipelineEvent(type="rtsi.session", data={"active": True})
        yield PipelineEvent(
            type="rtsi.await_user",
            data={"kind": "confirmation", "question": "Should I send?", "timeout_s": 10},
        )
        awaiting.set()
        ans = await await_user_handler({"kind": "confirmation", "question": "Should I send?", "timeout_s": 10})
        received_answers.append(ans)
        yield PipelineEvent(type="llm.final", data=f"Resumed: {ans}")
        yield PipelineEvent(type="pipeline.completed", data={"mode": "text_to_voice"})

    monkeypatch.setattr(ws_mod, "LlamaRealtimeSession", FakeSTT)
    monkeypatch.setattr(ws_mod, "text_to_voice", fake_text_to_voice)

    await session.handle_control_message(json.dumps({
        "type": "text_input",
        "application": "quince",
        "text": "send the email",
    }))
    await asyncio.wait_for(awaiting.wait(), timeout=1.0)
    first_task = session.active_turn_task

    # User speaks their answer via start -> audio -> stop while awaiting_user
    await session.handle_control_message(json.dumps({"type": "start", "application": "quince"}))
    await session.handle_audio_frame(b"\x01\x02" * 16)
    await session.handle_control_message(json.dumps({"type": "stop"}))

    await asyncio.wait_for(first_task, timeout=1.0)
    assert received_answers == ["yes go ahead"]
    assert any(
        m.get("type") == "llm.final" and m.get("data") == "Resumed: yes go ahead"
        for m in fake_ws.sent_json
    )


@pytest.mark.asyncio
async def test_ws_barge_in_start_cancels_active_turn_and_terminates_mcp(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "quince"

    turn_started = asyncio.Event()
    turn_cancelled = asyncio.Event()
    mcp_calls: list[str] = []

    class FakeMCP:
        session_active = True

        async def tool_call(self, tool_id: str, arguments=None):
            mcp_calls.append(tool_id)
            return {"success": True, "terminate": True}

    class FakeSTT:
        def __init__(self, **kwargs):
            pass

        async def connect(self):
            pass

        async def close(self):
            pass

    async def slow_turn(*, text, config, messages=None, await_user_handler=None):
        yield PipelineEvent(type="rtsi.session", data={"active": True})
        turn_started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            turn_cancelled.set()
            raise

    monkeypatch.setattr(ws_mod, "quince_mcp", FakeMCP())
    monkeypatch.setattr(ws_mod, "LlamaRealtimeSession", FakeSTT)
    monkeypatch.setattr(ws_mod, "text_to_voice", slow_turn)

    await session.handle_control_message(json.dumps({
        "type": "text_input",
        "application": "quince",
        "text": "browse something",
    }))
    await asyncio.wait_for(turn_started.wait(), timeout=1.0)

    # Barge-in with a new voice START while not awaiting_user
    await session.handle_control_message(json.dumps({"type": "start", "application": "quince"}))

    assert turn_cancelled.is_set()
    assert mcp_calls == ["terminate"]
    assert session.started is True


@pytest.mark.asyncio
async def test_ws_voice_start_buffers_early_audio_and_empty_stop_completes(monkeypatch):
    fake_ws = FakeWebSocket()
    session = ws_mod.VoiceSession(fake_ws)
    session.application = "quince"

    connect_gate = asyncio.Event()
    connect_entered = asyncio.Event()
    received_audio: list[bytes] = []

    class SlowSTT:
        def __init__(self, **_kwargs):
            pass

        async def connect(self):
            connect_entered.set()
            await connect_gate.wait()

        async def send_audio(self, pcm: bytes):
            received_audio.append(pcm)

        async def clear(self):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(ws_mod, "LlamaRealtimeSession", SlowSTT)

    start_task = asyncio.create_task(
        session.handle_control_message(
            json.dumps({"type": "start", "application": "quince", "synthesize_speech": False})
        )
    )
    await asyncio.wait_for(connect_entered.wait(), timeout=1.0)

    # Audio frame arriving while _start_stt() is still connecting must buffer, not error
    await session.handle_audio_frame(b"\x01\x00\x02\x00")
    assert not any(m.get("type") == "error" for m in fake_ws.sent_json)

    connect_gate.set()
    await asyncio.wait_for(start_task, timeout=1.0)

    assert session.started is True
    assert received_audio == [b"\x01\x00\x02\x00"]
    started_evt = [m for m in fake_ws.sent_json if m.get("type") == "started"][-1]
    assert started_evt["mode"] == "voice_to_voice"
    assert started_evt["data"]["mode"] == "voice_to_voice"
    assert session._build_voice_pipeline_config(session.require_config()).synthesize_speech is False

    # Empty audio stop on another turn emits stt.final + pipeline.completed cleanly
    session2 = ws_mod.VoiceSession(FakeWebSocket())
    session2.application = "quince"
    session2.started = True
    await session2.handle_control_message(json.dumps({"type": "stop"}))
    types = [m.get("type") for m in session2.ws.sent_json]
    assert "stt.final" in types
    assert "pipeline.completed" in types


