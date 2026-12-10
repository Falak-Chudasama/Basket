from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from src.schemas.ChatSchema import Message
from src.services.chat import chat_pipeline as cp


def _tool_schema(tool_id: str, required: list[str] | None = None) -> dict[str, Any]:
    return {
        "tool_id": tool_id,
        "description": f"Tool {tool_id}",
        "arguments": {
            arg: {"type": "string", "description": arg}
            for arg in (required or [])
        },
        "required_arguments": required or [],
    }


class FakeQuinceMCP:
    def __init__(self, responses: dict[str, list[dict[str, Any]]]):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.session_active = False

    def get_openai_tools(self, result: dict[str, Any]):
        return [
            {
                "type": "function",
                "function": {
                    "name": t["tool_id"],
                    "description": t["description"],
                    "parameters": {
                        "type": "object",
                        "properties": t.get("arguments", {}),
                        "required": t.get("required_arguments", []),
                    },
                },
            }
            for t in result.get("children", [])
        ]

    async def get_root(self):
        return await self.tool_call("root")

    async def tool_call(self, tool_id: str, arguments: dict[str, Any] | None = None):
        self.calls.append((tool_id, arguments))
        queue = self.responses.get(tool_id)
        if not queue:
            return {"success": True, "terminate": True, "children": [], "message": "done"}
        res = queue.pop(0) if len(queue) > 1 else queue[0]
        if tool_id in ("terminate", "root--chat") or res.get("terminate"):
            self.session_active = False
        elif tool_id != "root":
            self.session_active = True
        return res


@pytest.mark.asyncio
async def test_rtsi_speak_emits_immediately_before_final_llm_reply(monkeypatch):
    speak_seen_while_mcp_running = False
    second_step_entered = asyncio.Event()

    class TimedFakeMCP(FakeQuinceMCP):
        async def tool_call(self, tool_id: str, arguments: dict[str, Any] | None = None):
            if tool_id == "root--browser--open-tab":
                second_step_entered.set()
            return await super().tool_call(tool_id, arguments)

    fake_mcp = TimedFakeMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "speak": "On it.",
            "mode_prompt": "RTSI MODE",
            "rtsi": {"state": "ENTRY", "step": 0, "max_hops": 10},
            "children": [_tool_schema("root--browser--open-tab", ["url"])],
        }],
        "root--browser--open-tab": [{
            "success": True,
            "was_category_call": True,
            "terminate": True,
            "children": [],
            "message": "Opened tab.",
        }],
    })

    llm_calls = iter([
        {"id": "c1", "name": "root--browser", "arguments": "{}"},
        {"id": "c2", "name": "root--browser--open-tab", "arguments": '{"url": "https://example.com"}'},
    ])

    async def fake_llm(**kwargs):
        return next(llm_calls)

    async def fake_stream(**kwargs):
        yield "Done opening example.com."

    async def fake_tts(*, text: str, config):
        yield b"\x01\x02" * 10

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)
    monkeypatch.setattr(cp, "get_llm_response_stream", fake_stream)
    monkeypatch.setattr(cp, "text_to_speech", fake_tts)
    monkeypatch.setattr(cp.quince_chats, "get_immediate_previous_response", lambda: "<NONE>")
    monkeypatch.setattr(cp.tiered_context, "get_formatted_commands", lambda app: "")
    monkeypatch.setattr(cp.tiered_context, "append_chat_turn", lambda **kw: None)

    async def fake_retrieve_tiered(**kw):
        return {"chat_chunks": [], "notes_chunks": [], "all_fused": []}

    monkeypatch.setattr(cp.tiered_context, "retrieve_tiered_context", fake_retrieve_tiered)

    events: list[cp.PipelineEvent] = []
    cfg = cp.VoicePipelineConfig(application="quince", chat_id="c1", synthesize_speech=True)

    async for ev in cp.text_to_voice(text="open example.com", config=cfg):
        events.append(ev)
        if ev.type == "rtsi.speak" and not second_step_entered.is_set():
            speak_seen_while_mcp_running = True

    event_types = [e.type for e in events]
    assert speak_seen_while_mcp_running is True
    assert "rtsi.speak" in event_types
    assert event_types.index("tts.audio") < event_types.index("llm.final")
    assert any(e.type == "rtsi.speak" and e.data == "On it." for e in events)


@pytest.mark.asyncio
async def test_rtsi_replaces_trims_stale_observations(monkeypatch):
    seen_prompts: list[list[Message]] = []

    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "mode_prompt": "RTSI MODE",
            "rtsi": {"state": "ENTRY", "step": 0, "max_hops": 10},
            "children": [_tool_schema("root--browser--open-tab", ["url"])],
        }],
        "root--browser--open-tab": [{
            "success": True,
            "was_category_call": True,
            "replaces": "observation",
            "result": {"observation": "OLD_DOM_SNAPSHOT_11111", "observation_id": 1},
            "rtsi": {"state": "DECIDE", "step": 1, "max_hops": 10},
            "children": [_tool_schema("root--browser--refresh-page")],
        }],
        "root--browser--refresh-page": [{
            "success": True,
            "was_category_call": True,
            "replaces": "observation",
            "result": {"observation": "NEW_DOM_SNAPSHOT_22222", "observation_id": 2},
            "rtsi": {"state": "DECIDE", "step": 2, "max_hops": 10},
            "children": [_tool_schema("root--browser--successful-termination")],
        }],
        "root--browser--successful-termination": [{
            "success": True,
            "terminate": True,
            "children": [],
            "message": "Finished.",
        }],
    })

    llm_calls = iter([
        {"id": "c1", "name": "root--browser", "arguments": "{}"},
        {"id": "c2", "name": "root--browser--open-tab", "arguments": '{"url": "https://a.test"}'},
        {"id": "c3", "name": "root--browser--refresh-page", "arguments": "{}"},
        {"id": "c4", "name": "root--browser--successful-termination", "arguments": "{}"},
    ])

    async def fake_llm(*, messages, **kwargs):
        seen_prompts.append(list(messages))
        return next(llm_calls)

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    result_msgs = await cp.agent_loop(messages=[Message(role="user", content="check page")], config=cfg)

    # On step 4 (after refresh-page replaced observation), OLD_DOM_SNAPSHOT_11111 must be gone!
    step4_text = "\n".join(str(m.content) for m in seen_prompts[3])
    assert "OLD_DOM_SNAPSHOT_11111" not in step4_text
    assert "[superseded]" in step4_text
    assert "NEW_DOM_SNAPSHOT_22222" in step4_text
    # Mode prompt must be injected in reminder message, not duplicated inside tool JSON
    assert str(seen_prompts[1][-1].content) == "RTSI MODE"
    tool_msgs = [str(m.content) for m in result_msgs if m.role == "tool"]
    assert all("RTSI MODE" not in c for c in tool_msgs)


@pytest.mark.asyncio
async def test_rtsi_max_hops_caps_loop(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "rtsi": {"state": "ENTRY", "step": 0, "max_hops": 3},
            "children": [_tool_schema("root--browser--refresh-page")],
        }],
        "root--browser--refresh-page": [{
            "success": True,
            "was_category_call": True,
            "rtsi": {"state": "DECIDE", "step": 1, "max_hops": 3},
            "children": [_tool_schema("root--browser--refresh-page")],
        }],
    })

    step = 0

    async def fake_llm(**kwargs):
        nonlocal step
        step += 1
        if step == 1:
            return {"id": "c1", "name": "root--browser", "arguments": "{}"}
        return {"id": f"c{step}", "name": "root--browser--refresh-page", "arguments": "{}"}

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    await cp.agent_loop(messages=[Message(role="user", content="loop forever")], config=cfg)

    # 1 root call + 3 capped hops = 4 total MCP calls
    non_root_calls = [c for c in fake_mcp.calls if c[0] != "root"]
    assert len(non_root_calls) == 3


@pytest.mark.asyncio
async def test_await_user_resumes_on_yes_without_dropping_to_root_chat(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "mode_prompt": "RTSI MODE",
            "rtsi": {"state": "ENTRY", "max_hops": 10},
            "children": [_tool_schema("root--browser--click", ["ref"])],
        }],
        "root--browser--click": [{
            "success": True,
            "was_category_call": True,
            "children": [],
            "rtsi": {"state": "AWAITING_USER", "max_hops": 10},
            "await_user": {"kind": "confirmation", "question": "Should I send this?", "timeout_s": 5},
            "speak": "Should I send this?",
        }],
        "root--browser--provide-answer": [{
            "success": True,
            "was_category_call": True,
            "rtsi": {"state": "DECIDE", "max_hops": 10},
            "result": {"confirmed": True},
            "children": [_tool_schema("root--browser--successful-termination")],
        }],
        "root--browser--successful-termination": [{
            "success": True,
            "terminate": True,
            "children": [],
            "message": "Sent.",
        }],
    })

    llm_calls = iter([
        {"id": "c1", "name": "root--browser", "arguments": "{}"},
        {"id": "c2", "name": "root--browser--click", "arguments": '{"ref": "e9"}'},
        {"id": "c3", "name": "root--browser--successful-termination", "arguments": "{}"},
    ])

    async def fake_llm(**kwargs):
        return next(llm_calls)

    emitted: list[cp.PipelineEvent] = []

    async def emit_event(ev: cp.PipelineEvent):
        emitted.append(ev)

    async def fake_await_user(payload: dict[str, Any]) -> str:
        assert payload["kind"] == "confirmation"
        return "yes"

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    await cp.agent_loop(
        messages=[Message(role="user", content="click send")],
        config=cfg,
        emit_event=emit_event,
        await_user_handler=fake_await_user,
    )

    called_tools = [c[0] for c in fake_mcp.calls]
    assert "root--chat" not in called_tools
    assert ("root--browser--provide-answer", {"answer": "yes"}) in fake_mcp.calls
    assert "root--browser--successful-termination" in called_tools
    # Speak emitted once for the question + rtsi.await_user emitted
    speak_events = [e for e in emitted if e.type == "rtsi.speak"]
    assert len(speak_events) == 1
    assert speak_events[0].data == "Should I send this?"
    assert any(e.type == "rtsi.await_user" for e in emitted)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["no", "timeout"])
async def test_await_user_aborts_safely_on_no_or_timeout(monkeypatch, mode):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "rtsi": {"state": "ENTRY", "max_hops": 10},
            "children": [_tool_schema("root--browser--click", ["ref"])],
        }],
        "root--browser--click": [{
            "success": True,
            "was_category_call": True,
            "children": [],
            "rtsi": {"state": "AWAITING_USER", "max_hops": 10},
            "await_user": {"kind": "confirmation", "question": "Should I delete this?", "timeout_s": 0.05},
            "speak": "Should I delete this?",
        }],
        "root--browser--provide-answer": [{
            "success": True,
            "was_category_call": True,
            "rtsi": {"state": "DECIDE", "max_hops": 10},
            "result": {"user_declined": True},
            "children": [_tool_schema("root--browser--unsuccessful-termination")],
        }],
        "root--browser--unsuccessful-termination": [{
            "success": True,
            "terminate": True,
            "children": [],
            "message": "Cancelled by user.",
        }],
    })

    llm_calls = iter([
        {"id": "c1", "name": "root--browser", "arguments": "{}"},
        {"id": "c2", "name": "root--browser--click", "arguments": '{"ref": "e3"}'},
        {"id": "c3", "name": "root--browser--unsuccessful-termination", "arguments": "{}"},
    ])

    async def fake_llm(**kwargs):
        return next(llm_calls)

    async def fake_await_user(payload: dict[str, Any]) -> str:
        if mode == "timeout":
            await asyncio.sleep(1.0)
        return "no"

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    await cp.agent_loop(
        messages=[Message(role="user", content="delete item")],
        config=cfg,
        await_user_handler=fake_await_user,
    )

    assert "root--chat" not in [c[0] for c in fake_mcp.calls]
    assert ("root--browser--provide-answer", {"answer": "no"}) in fake_mcp.calls
    assert "root--browser--unsuccessful-termination" in [c[0] for c in fake_mcp.calls]


@pytest.mark.asyncio
async def test_rtsi_mode_skips_router_and_surfaces_extension_disconnect(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser"), _tool_schema("root--chat")]}],
        "root--browser": [{
            "success": False,
            "error": "Chrome extension not connected",
            "error_code": "extension_not_connected",
            "children": [],
        }],
    })

    llm_calls = 0

    async def fake_llm(**kwargs):
        nonlocal llm_calls
        llm_calls += 1
        return {"id": "unexpected", "name": "root--chat", "arguments": "{}"}

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False, mode="rtsi")
    with pytest.raises(cp.RtsiExtensionNotConnectedError, match="Chrome extension not connected"):
        await cp.agent_loop(messages=[Message(role="user", content="Open Amazon in Chrome")], config=cfg)

    assert llm_calls == 0
    assert fake_mcp.calls[1][0] == "root--browser"


@pytest.mark.asyncio
async def test_auto_mode_browser_prompt_falls_back_to_rtsi_when_router_picks_chat(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser"), _tool_schema("root--chat")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "mode_prompt": "RTSI MODE",
            "rtsi": {"state": "ENTRY", "max_hops": 5},
            "children": [_tool_schema("root--browser--successful-termination")],
        }],
        "root--browser--successful-termination": [{
            "success": True,
            "terminate": True,
            "children": [],
            "message": "Opened Amazon.",
        }],
    })

    llm_calls = iter([
        {"id": "c1", "name": "root--chat", "arguments": "{}"},
        {"id": "c2", "name": "root--browser--successful-termination", "arguments": "{}"},
    ])

    async def fake_llm(**kwargs):
        return next(llm_calls)

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False, mode="auto")
    await cp.agent_loop(messages=[Message(role="user", content="Open Amazon in Chrome")], config=cfg)

    called_tools = [c[0] for c in fake_mcp.calls]
    assert "root--chat" not in called_tools
    assert "root--browser" in called_tools
    assert "root--browser--successful-termination" in called_tools


def test_prune_agent_messages_keeps_latest_user_and_no_middle_system_and_amazon_search_matches():
    assert cp._is_browser_interaction_prompt(
        "On amazon, search it up the price of NVIDIA RTX 5090, and are the specs and all"
    )

    msgs = [
        Message(role="system", content="SYS"),
        Message(role="user", content="Hey"),
        Message(role="assistant", content="Hi!"),
        Message(role="user", content="On amazon, search RTX 5090"),
        Message(role="assistant", content="", tool_calls=[{"id": "1", "function": {"name": "root--browser", "arguments": "{}"}}]),
        Message(role="tool", tool_call_id="1", content="x" * 1000),
        Message(role="assistant", content="", tool_calls=[{"id": "2", "function": {"name": "root--browser--open-tab", "arguments": "{}"}}]),
        Message(role="tool", tool_call_id="2", content="y" * 1000),
    ]
    pruned = cp._prune_agent_messages(msgs, max_total_chars=500)
    assert pruned[0].role == "system"
    assert "[Context compacted:" in str(pruned[0].content)
    assert pruned[1].role == "user"
    assert pruned[1].content == "On amazon, search RTX 5090"
    assert all(m.role != "system" for m in pruned[1:])
