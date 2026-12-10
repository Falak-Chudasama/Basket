from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from google.genai import types

from src.clients import gemini_llm as gl
from src.core import configs
from src.schemas.ChatSchema import ChatRequest, Message
from src.services.chat import chat_pipeline as cp


def test_env_gemini_keys_and_oauth_coexistence(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", '["key_one", "key_two", "key_one"]')
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "oauth-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "oauth-client-secret")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEYS", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    assert configs.get_gemini_api_keys() == ["key_one", "key_two"]
    assert configs.os.getenv("GOOGLE_CLIENT_ID") == "oauth-client-id"
    assert configs.os.getenv("GOOGLE_CLIENT_SECRET") == "oauth-client-secret"


def test_resolve_gemini_model_maps_local_names():
    assert gl._resolve_gemini_model(None) == configs.GEMINI_MODEL_NAME
    assert gl._resolve_gemini_model("") == configs.GEMINI_MODEL_NAME
    assert gl._resolve_gemini_model("quince-llm") == configs.GEMINI_MODEL_NAME
    assert gl._resolve_gemini_model("gemini-2.5-pro") == "gemini-2.5-pro"
    assert gl._resolve_gemini_model("models/gemini-2.5-flash") == "gemini-2.5-flash"


@pytest.mark.asyncio
async def test_circular_key_manager_rotates_on_429_and_recovers():
    mgr = gl.CircularKeyManager(
        provider_name="Gemini",
        keys_getter=lambda: ["k1", "k2", "k3"],
        env_var_hint="GEMINI_API_KEYS",
        default_cooldown_429=30.0,
    )
    attempts: list[str] = []

    async def flaky(key: str) -> str:
        attempts.append(key)
        if key == "k1":
            raise HTTPException(status_code=429, detail="Resource exhausted")
        return f"ok:{key}"

    result = await mgr.execute_with_circular_retry(flaky)
    assert result == "ok:k2"
    assert attempts == ["k1", "k2"]
    st = mgr.status()
    assert st["keys"][0]["status"] == "cooldown"
    assert st["keys"][1]["status"] == "healthy"


def test_gemini_config_handles_tools_json_schema_and_thought_cache():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "root--browser--open-tab",
                "description": "Open a URL",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {"type": ["string", "null"], "maxLength": 2048},
                    },
                    "required": ["url"],
                    "additionalProperties": False,
                },
            },
        }
    ]
    req_tools = ChatRequest(
        messages=[Message(role="user", content="Open Amazon")],
        tools=tools,
        tool_choice="required",
        is_tool_call_request=True,
        cloud=True,
    )
    sys_inst, contents = gl._convert_messages_to_gemini(req_tools)
    cfg, names = gl._build_generate_config(req_tools, sys_inst)
    assert names == ["root--browser--open-tab"]
    assert cfg.tool_config is not None
    mode_val = getattr(cfg.tool_config.function_calling_config.mode, "value", cfg.tool_config.function_calling_config.mode)
    assert mode_val == "ANY"
    assert list(cfg.tool_config.function_calling_config.allowed_function_names or []) == ["root--browser--open-tab"]

    # JSON schema grammar converts to response_mime_type + response_json_schema
    req_schema = ChatRequest(
        messages=[Message(role="user", content="Return JSON")],
        grammar=json.dumps({"type": "object", "properties": {"status": {"type": "string"}}}),
        cloud=True,
    )
    sys2, _ = gl._convert_messages_to_gemini(req_schema)
    cfg2, _ = gl._build_generate_config(req_schema, sys2)
    assert cfg2.response_mime_type == "application/json"
    assert cfg2.response_json_schema == {"type": "object", "properties": {"status": {"type": "string"}}}

    # Thought-signature content cache preservation for multi-turn tool replay
    cid = "call_cached_test_1"
    raw_content = types.Content(
        role="model",
        parts=[types.Part(function_call=types.FunctionCall(name="root--browser--open-tab", args={"url": "https://amazon.in"}), thought_signature=b"sig123")],
    )
    gl._cache_thought_content(cid, raw_content)
    replay_req = ChatRequest(
        messages=[
            Message(role="user", content="Open Amazon"),
            Message(
                role="assistant",
                content="",
                tool_calls=[{"id": cid, "type": "function", "function": {"name": "root--browser--open-tab", "arguments": '{"url":"https://amazon.in"}'}}],
            ),
            Message(role="tool", tool_call_id=cid, content='{"ok": true}'),
        ],
        cloud=True,
    )
    _, replay_contents = gl._convert_messages_to_gemini(replay_req)
    assert replay_contents[1] is raw_content
    assert replay_contents[2].parts[0].function_response.name == "root--browser--open-tab"


@pytest.mark.asyncio
async def test_chat_pipeline_routes_cloud_to_gemini_and_local_to_llama(monkeypatch):
    calls: list[str] = []

    async def fake_llama_non_stream(req: ChatRequest):
        calls.append("llama_non_stream")
        return {"id": "local", "name": "terminate", "arguments": "{}"}

    async def fake_llama_stream(req: ChatRequest, **kwargs):
        calls.append("llama_stream")
        async def _gen():
            yield "local-token"
        return StreamingResponse(_gen(), media_type="text/plain")

    async def fake_gemini_non_stream(req: ChatRequest):
        calls.append("gemini_non_stream")
        return {"id": "gem_1", "name": "terminate", "arguments": "{}"}

    async def fake_gemini_stream(req: ChatRequest, **kwargs):
        calls.append("gemini_stream")
        async def _gen():
            yield "cloud-token"
        return StreamingResponse(_gen(), media_type="text/plain")

    monkeypatch.setattr(cp, "_chat_completion_non_streaming", fake_llama_non_stream)
    monkeypatch.setattr(cp, "_chat_completion_streaming", fake_llama_stream)
    monkeypatch.setattr(cp, "gemini_chat_completion_non_streaming", fake_gemini_non_stream)
    monkeypatch.setattr(cp, "gemini_chat_completion_streaming", fake_gemini_stream)

    cloud_cfg = cp.VoicePipelineConfig(application="quince", model="quince-llm", cloud=True)
    res_cloud = await cp.get_llm_response(
        messages=[Message(role="user", content="Open Amazon")],
        config=cloud_cfg,
        tools=[{"type": "function", "function": {"name": "terminate", "parameters": {"type": "object", "properties": {}}}}],
        abstract_tool_use=True,
    )
    assert res_cloud["id"] == "gem_1"
    toks_cloud = [t async for t in cp.get_llm_response_stream(messages=[Message(role="user", content="Hi")], config=cloud_cfg)]
    assert toks_cloud == ["cloud-token"]

    local_cfg = cp.VoicePipelineConfig(application="quince", model="quince-llm", cloud=False)
    res_local = await cp.get_llm_response(
        messages=[Message(role="user", content="Open Amazon")],
        config=local_cfg,
        tools=[{"type": "function", "function": {"name": "terminate", "parameters": {"type": "object", "properties": {}}}}],
        abstract_tool_use=True,
    )
    assert res_local["id"] == "local"
    toks_local = [t async for t in cp.get_llm_response_stream(messages=[Message(role="user", content="Hi")], config=local_cfg)]
    assert toks_local == ["local-token"]

    assert calls == ["gemini_non_stream", "gemini_stream", "llama_non_stream", "llama_stream"]


@pytest.mark.asyncio
async def test_gemini_attaches_extra_images_and_agent_loop_forwards_only_for_cloud(monkeypatch):
    import base64
    raw_jpg = base64.b64encode(b"\xff\xd8\xff\xe0test").decode("ascii")
    req = ChatRequest(
        messages=[Message(role="user", content="What is on screen?")],
        cloud=True,
        extra_images=[{"mime_type": "image/jpeg", "data_base64": raw_jpg}],
    )
    _, contents = gl._convert_messages_to_gemini(req)
    last_parts = contents[-1].parts or []
    assert any(getattr(p, "inline_data", None) is not None and p.inline_data.data == b"\xff\xd8\xff\xe0test" for p in last_parts)

    # Ensure agent_loop pops rtsi_screenshot cleanly out of tool JSON and forwards only when cloud=True
    seen_extra_images: list[Any] = []
    seen_tool_texts: list[str] = []

    class FakeMcp:
        def get_openai_tools(self, res):
            return [{"type": "function", "function": {"name": t["tool_id"], "parameters": {"type": "object", "properties": {}}}} for t in res.get("children", [])]

        async def get_root(self):
            return {"success": True, "children": [{"tool_id": "root--browser", "description": "Browser"}]}

        async def tool_call(self, tool_id, arguments=None):
            if tool_id == "root--browser":
                return {
                    "success": True,
                    "was_category_call": True,
                    "rtsi": {"state": "DECIDE", "max_hops": 6},
                    "rtsi_screenshot": {"mime_type": "image/jpeg", "data_base64": raw_jpg},
                    "children": [{"tool_id": "root--browser--successful-termination", "description": "Done"}],
                }
            return {"success": True, "terminate": True, "children": [], "message": "Done"}

    llm_steps = iter([
        {"id": "c2", "name": "root--browser--successful-termination", "arguments": "{}"},
    ])

    async def fake_get_llm(*, messages, extra_images=None, **kwargs):
        seen_extra_images.append(extra_images)
        for m in messages:
            if m.role == "tool":
                seen_tool_texts.append(str(m.content))
        return next(llm_steps)

    monkeypatch.setattr(cp, "quince_mcp", FakeMcp())
    monkeypatch.setattr(cp, "get_llm_response", fake_get_llm)

    await cp.agent_loop(
        messages=[Message(role="user", content="Open amazon")],
        config=cp.VoicePipelineConfig(application="quince", mode="rtsi", cloud=True),
    )

    assert seen_extra_images == [[{"mime_type": "image/jpeg", "data_base64": raw_jpg}]]
    assert all("rtsi_screenshot" not in t and raw_jpg not in t for t in seen_tool_texts)
