from __future__ import annotations

import json
from typing import Any

import pytest

from src.core.configs import (
    AGENT_MAX_BROWSER_ACTIONS,
    AGENT_MAX_MODEL_CALLS,
    AGENT_MAX_MODEL_CALLS_CEILING,
)
from src.schemas.ChatSchema import Message
from src.services.chat import chat_pipeline as cp
from src.services.chat.observation_manager import (
    INTERNAL_CHUNK_TOOL_NAME,
    ObservationBuffer,
    format_tool_result_for_llm,
)
from src.services.chat.task_ledger import TaskLedger
from tests.test_rtsi_contract import FakeQuinceMCP, _tool_schema


def test_field_aware_observation_preserves_identity_tail_prices_and_chunks():
    buf = ObservationBuffer(chunk_size=600)
    filler = "\n".join(f"Paragraph filler line {i} describing unrelated boilerplate." for i in range(60))
    big_obs = (
        "[PAGE] Hardware Store | https://shop.example.com/gpu\n"
        "[VIEWPORT] 0% AT TOP | ~0.0 above | ~4.0 below | can_scroll: down\n"
        "[FOCUS] [e2] searchbox value=\"rtx 5090\"\n"
        "[MODAL] [e3] dialog \"Region\" open — dismiss with Escape\n"
        + filler
        + '\n[e88] link "NVIDIA RTX 5090 Founders Edition - $1,999.00 IN STOCK"\n'
        "Shipping total: $0.00 API_KEY=sk-secret-1234567890abcdef"
    )
    payload = {
        "success": True,
        "result": {
            "observation": big_obs,
            "observation_id": 4,
            "observation_meta": {"url": "https://shop.example.com/gpu", "title": "Hardware Store"},
        },
        "rtsi": {"state": "DECIDE", "step": 2, "observation_id": 4},
    }

    cleaned_json = format_tool_result_for_llm(
        payload,
        obs_buffer=buf,
        source_tool="root--browser--refresh-page",
        max_obs_chars=1200,
    )
    cleaned = json.loads(cleaned_json)
    obs = cleaned["result"]["observation"]

    assert "[PAGE] Hardware Store | https://shop.example.com/gpu" in obs
    assert "[FOCUS] [e2] searchbox" in obs
    assert "[MODAL] [e3] dialog" in obs
    assert "NVIDIA RTX 5090 Founders Edition - $1,999.00 IN STOCK" in obs
    assert "Shipping total: $0.00" in obs
    assert "sk-secret-1234567890abcdef" not in obs
    assert "[REDACTED_API_KEY]" in obs
    assert "chunk_id='obs_1'" in obs
    assert buf.has_chunks() is True

    chunk_res = buf.get_chunk("obs_1", query="RTX 5090")
    assert chunk_res["success"] is True
    assert "$1,999.00" in chunk_res["result"]["text"]


def test_compaction_and_ledger_preserve_goal_facts_urls_and_latest_tool_result():
    ledger = TaskLedger(
        goal="Compare RTX 5090 prices across two stores",
        safety_policies=["Never invent prices."],
    )
    ledger.record_tool_step(
        step=1,
        tool_id="root--browser--open-tab",
        arguments={"url": "https://store-a.example/rtx5090"},
        tool_result={
            "success": True,
            "result": {"url": "https://store-a.example/rtx5090", "title": "Store A", "text": "Store A RTX 5090 $1999"},
        },
    )
    ledger.add_fact("Store A lists RTX 5090 at $1999", "https://store-a.example/rtx5090")

    messages = [
        Message(role="system", content="ROOT SYSTEM PROMPT"),
        Message(role="system", content="DateTime at the moment: 2026-12-12"),
        Message(role="user", content="Compare RTX 5090 prices across two stores"),
        Message(role="assistant", content="", tool_calls=[{"id": "c1", "function": {"name": "tool1", "arguments": '{"a": "' + "x" * 2000 + '"}'}}]),
        Message(role="tool", tool_call_id="c1", content="OLD OBS " + ("A" * 4000)),
        Message(role="assistant", content="", tool_calls=[{"id": "c2", "function": {"name": "tool2", "arguments": "{}"}}]),
        Message(role="tool", tool_call_id="c2", content="LATEST_OBSERVATION_STORE_B_2099"),
        Message(role="system", content="You just completed the following actions:\nStep 1..."),
    ]

    pruned = cp._prune_agent_messages(messages, max_total_chars=3000, ledger=ledger)
    joined_sys = "\n".join(str(m.content or "") for m in pruned if m.role == "system")
    assert "DateTime at the moment" in joined_sys
    assert "Compare RTX 5090 prices across two stores" in joined_sys
    assert "Store A lists RTX 5090 at $1999" in joined_sys
    assert "https://store-a.example/rtx5090" in joined_sys
    assert "You just completed the following actions" in str(pruned[-1].content or "")
    assert any("LATEST_OBSERVATION_STORE_B_2099" in str(m.content or "") for m in pruned)

    # Emergency compaction MUST NOT drop the latest tool observation
    emergency = cp._aggressively_compact_for_context(messages[:-1], ledger=ledger)
    joined_em = "\n".join(str(m.content or "") for m in emergency)
    assert "LATEST_OBSERVATION_STORE_B_2099" in joined_em
    assert "Store A lists RTX 5090 at $1999" in joined_em


@pytest.mark.asyncio
async def test_agent_loop_supports_chunk_tool_and_authoritative_budget(monkeypatch):
    # Ensure Basket ceiling accommodates Quince's 130-hop ceiling without silent 40-hop cutoffs
    assert AGENT_MAX_MODEL_CALLS >= AGENT_MAX_BROWSER_ACTIONS
    assert AGENT_MAX_MODEL_CALLS_CEILING >= 130

    big_text = (
        "[PAGE] Docs | https://docs.example.com/long\n"
        + ("Filler section text line.\n" * 240)
        + "\nFINAL_VERSION_TOKEN_9.4.2\n"
    )
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--web--fetch-webpage", ["url"])]}],
        "root--web--fetch-webpage": [{
            "success": True,
            "terminate": False,
            "was_category_call": False,
            "result": {"url": "https://docs.example.com/long", "text": big_text},
        }],
        "terminate": [{"success": True, "terminate": True, "children": [], "message": "Done"}],
    })

    seen_tools_step2: list[str] = []
    llm_calls = iter([
        {"id": "c1", "name": "root--web--fetch-webpage", "arguments": '{"url": "https://docs.example.com/long"}'},
        {"id": "c2", "name": INTERNAL_CHUNK_TOOL_NAME, "arguments": '{"chunk_id": "obs_1", "query": "FINAL_VERSION_TOKEN"}'},
        {"id": "c3", "name": "terminate", "arguments": "{}"},
    ])

    async def fake_llm(*, tools=None, **kwargs):
        names = [t["function"]["name"] for t in (tools or [])]
        if INTERNAL_CHUNK_TOOL_NAME in names:
            seen_tools_step2.extend(names)
        return next(llm_calls)

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    ledger = TaskLedger(goal="Check version in long docs")
    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    msgs = await cp.agent_loop(
        messages=[Message(role="user", content="Check version in long docs")],
        config=cfg,
        ledger=ledger,
    )

    assert INTERNAL_CHUNK_TOOL_NAME in seen_tools_step2
    assert any("FINAL_VERSION_TOKEN_9.4.2" in str(m.content or "") for m in msgs if m.role == "tool")
    assert "https://docs.example.com/long" in ledger.source_urls


def test_gemini_config_omits_thinking_budget_zero_by_default():
    from src.clients.gemini_llm import _build_generate_config
    from src.schemas.ChatSchema import ChatRequest

    req_default = ChatRequest(model="quince-llm", cloud=True, messages=[Message(role="user", content="Hi")], thinking=False)
    cfg_default, _ = _build_generate_config(req_default, None)
    assert getattr(cfg_default, "thinking_config", None) is None

    req_think = ChatRequest(model="quince-llm", cloud=True, messages=[Message(role="user", content="Hi")], thinking=True)
    cfg_think, _ = _build_generate_config(req_think, None)
    tc = getattr(cfg_think, "thinking_config", None)
    assert tc is not None and getattr(tc, "thinking_budget", None) == -1


def test_observation_manager_prioritizes_viewport_prices_over_header_links():
    from src.services.chat.observation_manager import ObservationBuffer, format_tool_result_for_llm

    nav_links = "\n".join(f'[e{i}] link "Department Category Link {i}"' for i in range(1, 55))
    big_amazon_like = (
        "[PAGE] Amazon RTX 5090 | https://www.amazon.com/s?k=RTX+5090\n"
        "[VIEWPORT] 0% AT TOP | ~0.0 above | ~4.2 below | can_scroll: down\n"
        + nav_links
        + '\n[e200] textbox "Search Amazon" [searchbox, enter-submits]\n'
        + '[e310] link "NVIDIA GeForce RTX 5090 Founders Edition — $1999.00" In Stock\n'
        + '[e311] link "ASUS ROG RTX 5090 — Price: $2299.00"\n'
        + "\nFooter links end."
    )
    buf = ObservationBuffer()
    out = format_tool_result_for_llm({"result": {"observation": big_amazon_like}}, obs_buffer=buf, max_obs_chars=2000)
    assert "$1999.00" in out
    assert "[e200]" in out
    assert buf.get_chunk("latest")["success"] is True
    missing = buf.get_chunk("obs_999")
    assert missing["success"] is False and "obs_1" in missing["message"]


@pytest.mark.asyncio
async def test_agent_loop_resets_stale_mcp_session_when_root_is_blocked(monkeypatch):
    import src.services.chat.chat_pipeline as cp
    from src.services.chat.task_ledger import TaskLedger

    fake_mcp = FakeQuinceMCP({
        "root": [
            {"success": False, "error": "not_allowed_in_state", "message": "Tool root is blocked while an active browser RTSI session is running."},
            {"success": True, "children": [_tool_schema("terminate")]},
        ],
        "reset": [{"success": True, "children": []}],
        "terminate": [{"success": True, "terminate": True, "children": [], "message": "Done"}],
    })

    async def fake_llm(**kwargs):
        return {"id": "c_term", "name": "terminate", "arguments": "{}"}

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    ledger = TaskLedger(goal="Say hi")
    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False, planner_llm_enabled=False)
    await cp.agent_loop(messages=[Message(role="user", content="Say hi")], config=cfg, ledger=ledger)
    called_ids = [c[0] for c in fake_mcp.calls]
    assert called_ids[:3] == ["root", "reset", "root"]
    assert "terminate" in called_ids
