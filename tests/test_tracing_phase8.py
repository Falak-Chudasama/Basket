from __future__ import annotations

from typing import Any

import pytest

from src.schemas.ChatSchema import Message
from src.services.chat import chat_pipeline as cp
from src.services.chat.execution_trace import get_recorded_trace
from src.services.chat.task_ledger import TaskLedger
from tests.test_rtsi_contract import FakeQuinceMCP, _tool_schema


@pytest.mark.asyncio
async def test_execution_trace_captures_full_run_and_redacts_secrets(monkeypatch):
    fake_mcp = FakeQuinceMCP({
        "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
        "root--browser": [{
            "success": True,
            "was_category_call": True,
            "rtsi": {"state": "ENTRY", "step": 0, "max_hops": 6},
            "children": [_tool_schema("root--browser--open-tab", ["url"])],
        }],
        "root--browser--open-tab": [{
            "success": True,
            "terminate": True,
            "children": [],
            "message": "Opened tab with token=sk-supersecret1234567890",
            "result": {
                "url": "https://example.com",
                "rtsi_outcome": {"status": "success", "completion_status": "completed", "final_url": "https://example.com"},
            },
        }],
    })
    steps = iter([
        {"id": "c1", "name": "root--browser", "arguments": "{}"},
        {"id": "c2", "name": "root--browser--open-tab", "arguments": '{"url": "https://example.com"}'},
    ])

    async def fake_llm(**kwargs):
        return next(steps)

    monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
    monkeypatch.setattr(cp, "get_llm_response", fake_llm)

    emitted: list[cp.PipelineEvent] = []

    async def capture_ev(ev: cp.PipelineEvent):
        emitted.append(ev)

    ledger = TaskLedger(goal="Open example.com", task_id="tsk_p8", trace_id="trc_p8")
    cfg = cp.VoicePipelineConfig(application="quince", synthesize_speech=False)
    await cp.agent_loop(
        messages=[Message(role="user", content="Open example.com")],
        config=cfg,
        emit_event=capture_ev,
        ledger=ledger,
    )

    trace = get_recorded_trace("trc_p8")
    assert trace is not None
    assert trace["task_id"] == "tsk_p8"
    assert len(trace["model_calls"]) == 2
    assert len(trace["tool_events"]) == 2
    assert len(trace["verification_events"]) >= 1
    assert "sk-supersecret1234567890" not in str(trace)
    assert any(e.type == "trace.summary" for e in emitted)
    # task_id and trace_id propagated to Quince root--browser entry
    root_browser_calls = [c for c in fake_mcp.calls if c[0] == "root--browser"]
    assert root_browser_calls[0][1]["task_id"] == "tsk_p8"
    assert root_browser_calls[0][1]["trace_id"] == "trc_p8"
