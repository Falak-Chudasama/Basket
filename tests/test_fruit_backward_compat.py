from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.apis import chat as chat_api
from src.apis import context as context_api
from src.schemas.VoiceSchema import TextInputRequest, VoiceStartRequest
from src.services.chat import chat_pipeline as cp


@pytest.mark.parametrize("fruit", ["cherry", "banana", "kiwi", "lemon", "plum"])
@pytest.mark.asyncio
async def test_other_fruits_bypass_mcp_and_rtsi_completely(monkeypatch, fruit):
    class ExplodingMCP:
        async def get_root(self):
            raise AssertionError("Non-Quince fruit must never invoke quince_mcp.get_root()")

        async def tool_call(self, *args, **kwargs):
            raise AssertionError("Non-Quince fruit must never invoke quince_mcp.tool_call()")

    async def fake_retrieve_tiered(**kwargs):
        return {
            "chat_chunks": [{"document": "Previous note", "metadata": {"role": "user"}}],
            "notes_chunks": [{"document": "Persistent fact"}],
            "all_fused": [],
        }

    async def fake_stream(*, messages, config):
        assert config.application == fruit
        sys_content = "\n".join(str(m.content) for m in messages if m.role == "system")
        assert "Your Exact Previous Response" not in sys_content
        assert "Previous note" in sys_content
        assert "Persistent fact" in sys_content
        yield "Hello "
        yield f"from {fruit}!"

    appended: list[dict] = []
    monkeypatch.setattr(cp, "quince_mcp", ExplodingMCP())
    monkeypatch.setattr(cp.tiered_context, "retrieve_tiered_context", fake_retrieve_tiered)
    monkeypatch.setattr(cp.tiered_context, "get_formatted_commands", lambda app: "")
    monkeypatch.setattr(cp.tiered_context, "append_chat_turn", lambda **kw: appended.append(kw))
    monkeypatch.setattr(cp, "get_llm_response_stream", fake_stream)

    cfg = cp.VoicePipelineConfig(
        application=fruit,
        chat_id="6737a9f8b4c21e001234abcd",
        retrieve_chat=True,
        retrieve_notes=True,
        synthesize_speech=False,
    )
    events = [ev async for ev in cp.chat_pipeline(text="How are things?", config=cfg)]

    types = [e.type for e in events]
    assert types == ["pipeline.started", "llm.token", "llm.token", "llm.final", "pipeline.completed"]
    assert events[3].data == f"Hello from {fruit}!"
    assert len(appended) == 1
    assert appended[0]["application"] == fruit


def test_cherry_rest_chat_endpoint_preserves_sse_contract(monkeypatch):
    app = FastAPI()
    app.include_router(chat_api.chatRouter)
    app.include_router(context_api.context_router)

    async def fake_retrieve_tiered(**kwargs):
        return {"chat_chunks": [], "notes_chunks": [], "all_fused": []}

    async def fake_stream(*, messages, config):
        yield "Cherry "
        yield "reply"

    class ExplodingMCP:
        async def get_root(self):
            raise AssertionError("REST /chat/text for cherry must not touch quince_mcp")

    monkeypatch.setattr(cp, "quince_mcp", ExplodingMCP())
    monkeypatch.setattr(cp.tiered_context, "retrieve_tiered_context", fake_retrieve_tiered)
    monkeypatch.setattr(cp.tiered_context, "get_formatted_commands", lambda app: "")
    monkeypatch.setattr(cp.tiered_context, "append_chat_turn", lambda **kw: None)
    monkeypatch.setattr(cp, "get_llm_response_stream", fake_stream)

    client = TestClient(app)
    resp = client.post(
        "/chat/text",
        json={
            "text": "Summarize my day",
            "application": "cherry",
            "chat_id": "6737a9f8b4c21e001234abcd",
            "retrieve_chat": True,
            "retrieve_notes": True,
            "synthesize_speech": False,
        },
    )

    assert resp.status_code == 200
    body = resp.text
    assert "event: delta" in body
    assert '"content": "Cherry "' in body
    assert "event: done" in body
    assert '"finish_reason": "stop"' in body
    assert "rtsi." not in body


def test_legacy_voice_and_text_schemas_remain_backward_compatible():
    # Minimal legacy payloads without any new optional fields must validate cleanly
    start_req = VoiceStartRequest.model_validate({"type": "start"})
    assert start_req.application == "quince"
    assert start_req.chat_id is None
    assert start_req.retrieve_chat is True
    assert start_req.retrieve_notes is True

    text_req = TextInputRequest.model_validate({"type": "text_input", "text": "hello", "application": "plum"})
    assert text_req.application == "plum"
    assert text_req.chat_id is None
    assert json.loads(text_req.model_dump_json())["text"] == "hello"
