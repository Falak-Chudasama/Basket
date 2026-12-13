from __future__ import annotations

import json
from typing import Any

import pytest

from src.schemas.ChatSchema import Message
from src.services.chat import chat_pipeline as cp
from tests.test_rtsi_contract import FakeQuinceMCP, _tool_schema


@pytest.mark.asyncio
async def test_recoverable_error_retries_and_succeeds(monkeypatch):
    seen_tool_messages: list[str] = []

    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--files--read-file", ["path"])]}],
        "root--files--read-file": [
            {
                "success": False,
                "error": "file_not_found",
                "message": "File missing at a.txt",
                "recoverable": True,
                "terminate": False,
            },
            {
                "success": True,
                "result": {"text": "hello world"},
                "terminate": True,
                "children": [],
            },
        ],
    })

    llm_calls = iter([
        {"id": "c1", "name": "root--files--read-file", "arguments": '{"path": "a.txt"}'},
        {"id": "c2", "name": "root--files--read-file", "arguments": '{"path": "b.txt"}'},
    ])

    async def fake_llm(*, messages, **kwargs):
        for m in messages:
            if m.role == "tool":
                seen_tool_messages.append(str(m.content))
        return next(llm_calls)

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False, max_consecutive_errors=3)
    msgs = await cp.agent_loop(messages=[Message(role="user", content="read file")], config=cfg)

    assert len(fake_mcp.calls) == 3  # root + failed call + retry call
    assert any("file_not_found" in tm for tm in seen_tool_messages)
    assert any("hello world" in str(m.content) for m in msgs if m.role == "tool")


@pytest.mark.asyncio
async def test_recoverable_error_cap_exits_cleanly(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--web--fetch-webpage", ["url"])]}],
        "root--web--fetch-webpage": [{
            "success": False,
            "error": "network_error",
            "message": "Connection reset",
            "recoverable": True,
            "terminate": False,
        }],
    })

    step = 0

    async def fake_llm(**kwargs):
        nonlocal step
        step += 1
        return {"id": f"c{step}", "name": "root--web--fetch-webpage", "arguments": f'{{"url": "https://x/{step}"}}'}

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False, max_consecutive_errors=2)
    await cp.agent_loop(messages=[Message(role="user", content="fetch url")], config=cfg)

    non_root_calls = [c for c in fake_mcp.calls if c[0] != "root"]
    assert len(non_root_calls) == 2


@pytest.mark.asyncio
async def test_non_rtsi_repeat_call_guard(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--system--get-cpu-usage")]}],
        "root--system--get-cpu-usage": [{
            "success": True,
            "terminate": False,
            "result": {"cpu": "10%"},
        }],
    })

    step = 0
    seen_hints: list[str] = []

    async def fake_llm(*, messages, **kwargs):
        nonlocal step
        step += 1
        for m in messages:
            if m.role == "system" and "Repeat-call notice" in str(m.content):
                seen_hints.append(str(m.content))
        return {"id": f"c{step}", "name": "root--system--get-cpu-usage", "arguments": "{}"}

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    await cp.agent_loop(messages=[Message(role="user", content="status")], config=cfg)

    non_root_calls = [c for c in fake_mcp.calls if c[0] != "root"]
    assert len(seen_hints) >= 1
    assert len(non_root_calls) == 3  # 1st call + 2nd injects hint + 3rd breaks cleanly


@pytest.mark.asyncio
async def test_voice_to_voice_persists_transcript_and_uses_tiered_rag(monkeypatch):
    appended_turns: list[dict[str, Any]] = []
    retrieved_queries: list[dict[str, Any]] = []

    async def fake_retrieve_tiered(**kwargs):
        retrieved_queries.append(kwargs)
        return {
            "chat_chunks": [{"document": "Earlier we talked about Rome", "metadata": {"role": "user"}}],
            "notes_chunks": [{"document": "User prefers window seats"}],
            "all_fused": [],
        }

    def fake_append_turn(**kwargs):
        appended_turns.append(kwargs)

    async def fake_stream(*, messages, config):
        # Verify tiered RAG context reached the LLM
        sys_text = "\n".join(str(m.content) for m in messages if m.role == "system")
        assert "Earlier we talked about Rome" in sys_text
        assert "User prefers window seats" in sys_text
        yield "Sure, checking flights."

    async def fake_tts(*, text: str, config):
        yield b"\x00\x01" * 8

    monkeypatch.setattr(cp.tiered_context, "retrieve_tiered_context", fake_retrieve_tiered)
    monkeypatch.setattr(cp.tiered_context, "append_chat_turn", fake_append_turn)
    monkeypatch.setattr(cp.tiered_context, "get_formatted_commands", lambda app: "")
    monkeypatch.setattr(cp.quince_chats, "get_immediate_previous_response", lambda: "<NONE>")
    monkeypatch.setattr(cp, "get_llm_response_stream", fake_stream)
    monkeypatch.setattr(cp, "text_to_speech", fake_tts)

    # Fast-path greeting skips agent_loop, testing voice_to_voice end-to-end without MCP
    # Also test non-greeting with fast_path_greetings=False and mocked agent_loop
    async def fake_agent_loop(*, messages, config, **kwargs):
        return list(messages)

    monkeypatch.setattr(cp, "agent_loop", fake_agent_loop)

    async def audio_gen():
        yield b"\x00\x00" * 160

    cfg = cp.VoicePipelineConfig(
        application="quince",
        chat_id="quince:chat:42",
        retrieve_chat=True,
        retrieve_notes=True,
    )
    events = [
        ev
        async for ev in cp.voice_to_voice(
            audio_stream=audio_gen(),
            config=cfg,
            final_transcript_hint="book a flight to Rome",
        )
    ]

    assert len(retrieved_queries) == 1
    assert retrieved_queries[0]["chat_id"] == "quince:chat:42"
    assert len(appended_turns) == 1
    assert appended_turns[0]["user_text"] == "book a flight to Rome"
    assert appended_turns[0]["assistant_text"] == "Sure, checking flights."
    assert any(e.type == "pipeline.completed" for e in events)


@pytest.mark.asyncio
async def test_quince_voice_greeting_fast_path_only_triggers_for_pure_greetings(monkeypatch):
    agent_calls = 0

    async def fake_agent_loop(*, messages, config, **kwargs):
        nonlocal agent_calls
        agent_calls += 1
        return list(messages)

    async def fake_stream(**kwargs):
        yield "Hi there!"

    async def fake_tts(*, text: str, config):
        yield b"\x00\x00" * 4

    monkeypatch.setattr(cp, "agent_loop", fake_agent_loop)
    monkeypatch.setattr(cp, "get_llm_response_stream", fake_stream)
    monkeypatch.setattr(cp, "text_to_speech", fake_tts)
    monkeypatch.setattr(cp.tiered_context, "get_formatted_commands", lambda app: "")
    monkeypatch.setattr(cp.quince_chats, "get_immediate_previous_response", lambda: "<NONE>")
    monkeypatch.setattr(cp, "append_chat_to_memory", lambda **kw: None)

    async def fake_retrieve(**kw):
        return []

    async def fake_get_all():
        return []

    monkeypatch.setattr(cp, "retrieve", fake_retrieve)
    monkeypatch.setattr(cp, "_get_commands", lambda **kw: type("C", (), {"get_all": staticmethod(fake_get_all)})())

    async def audio_gen():
        yield b"\x00\x00" * 32

    cfg = cp.VoicePipelineConfig(application="quince", fast_path_greetings=True)

    # 1. Pure greeting skips agent_loop
    _ = [e async for e in cp.voice_to_voice(audio_stream=audio_gen(), config=cfg, final_transcript_hint="hi!")]
    assert agent_calls == 0

    # 2. Greeting + command MUST NOT skip agent_loop
    _ = [e async for e in cp.voice_to_voice(audio_stream=audio_gen(), config=cfg, final_transcript_hint="hey open youtube")]
    assert agent_calls == 1


@pytest.mark.asyncio
async def test_llm_to_speech_emits_tokens_before_tts_finishes(monkeypatch):
    import asyncio

    async def fake_stream(**kwargs):
        yield "Hello world. "
        await asyncio.sleep(0.01)
        yield "Second sentence."

    tts_gate = asyncio.Event()
    tts_started = asyncio.Event()

    async def slow_tts(*, text: str, config):
        tts_started.set()
        await tts_gate.wait()
        yield b"\x00\x01" * 4

    monkeypatch.setattr(cp, "get_llm_response_stream", fake_stream)
    monkeypatch.setattr(cp, "text_to_speech", slow_tts)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=True)
    stream = cp.llm_to_speech(messages=[Message(role="user", content="hi")], config=cfg)

    seen_tokens: list[str] = []
    seen_audio = False

    async def _drive():
        nonlocal seen_audio
        async for ev in stream:
            if ev.type == "llm.token":
                seen_tokens.append(str(ev.data))
                if len(seen_tokens) >= 2:
                    tts_gate.set()
            elif ev.type == "tts.audio":
                seen_audio = True

    await asyncio.wait_for(_drive(), timeout=2.0)
    assert "".join(seen_tokens) == "Hello world. Second sentence."
    assert seen_audio is True
