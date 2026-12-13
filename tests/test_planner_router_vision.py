from __future__ import annotations

import base64
from typing import Any

import pytest

from src.clients.llama_llm import _abstract_response, _build_request
from src.schemas.ChatSchema import ChatRequest, Message
from src.services.chat import chat_pipeline as cp
from src.services.chat.execution_state import (
    ExecutionState,
    load_execution_checkpoint,
    save_execution_checkpoint,
)
from src.services.chat.model_router import resolve_role_allocation
from src.services.chat.task_ledger import TaskLedger
from src.services.chat.task_planner import (
    build_deterministic_plan,
    create_task_plan,
)
from tests.test_rtsi_contract import FakeQuinceMCP, _tool_schema


def test_deterministic_task_planner_decomposes_bill_and_reminder():
    prompt = (
        "Find my latest electricity bill, extract the amount and due date, "
        "and create a reminder two days before payment is due."
    )
    plan = build_deterministic_plan(prompt)
    assert plan.complexity in ("moderate", "complex")
    assert len(plan.subtasks) >= 3
    assert "files" in plan.required_capabilities
    assert "productivity" in plan.required_capabilities
    # Subtasks carry dependencies, capabilities, and verification conditions
    assert plan.subtasks[0].dependencies == []
    assert plan.subtasks[1].dependencies == [plan.subtasks[0].id]
    assert all(s.verification_condition for s in plan.subtasks)


@pytest.mark.asyncio
async def test_create_task_plan_falls_back_cleanly_on_invalid_planner_output():
    async def broken_planner(_prompt: str) -> str:
        return "not valid json at all"

    plan = await create_task_plan(
        "Find my electricity bill and create a reminder for Friday",
        planner_llm_fn=broken_planner,
    )
    assert len(plan.subtasks) >= 2
    assert plan.subtasks[0].status == "pending"


def test_execution_state_advances_dedupes_replans_and_checkpoints():
    plan = build_deterministic_plan("Search web for Package X, then read docs")
    ledger = TaskLedger(goal=plan.objective)
    state = ExecutionState(plan=plan, ledger=ledger, application="quince", chat_id="ckpt_1")

    first = state.next_ready_subtask()
    assert first is not None
    assert first.status == "in_progress"

    # Simulated leaf mutation completes first subtask and dedupes identical retry on same obs_id
    state.advance_from_tool_step(
        tool_id="root--web--fetch",
        arguments={"url": "https://pypi.org/project/fastapi/"},
        tool_result={
            "success": True,
            "terminate": False,
            "was_category_call": False,
            "result": {"url": "https://pypi.org/project/fastapi/", "text": "FastAPI 0.115.0"},
        },
    )
    assert plan.subtasks[0].status == "completed"

    # Mutating call dedupe on same obs_id
    state.advance_from_tool_step(
        tool_id="root--browser--click",
        arguments={"ref": "e9"},
        tool_result={"success": True, "terminate": False, "result": {}},
    )
    assert state.is_duplicate_operation("root--browser--click", {"ref": "e9"}) is True
    assert state.is_duplicate_operation("root--browser--refresh-page", {}) is False

    # Re-planning inserts fallback step on unrecoverable failure
    prev_len = len(plan.subtasks)
    state.advance_from_tool_step(
        tool_id="root--web--fetch",
        arguments={"url": "https://bad.invalid"},
        tool_result={"success": False, "recoverable": False, "error": "dns_failed", "result": {}},
    )
    assert plan.replan_count == 1
    assert len(plan.subtasks) == prev_len + 1

    save_execution_checkpoint(state)
    loaded = load_execution_checkpoint("quince", "ckpt_1")
    assert loaded is not None
    assert loaded["task_id"] == ledger.task_id


def test_tiered_model_router_enforces_local_first_and_privacy_boundary(monkeypatch):
    monkeypatch.setattr("src.services.chat.model_router.GEMINI_API_KEYS", ["AIzaFakeKeyForTest"])
    cfg_local = cp.VoicePipelineConfig(
        application="quince",
        cloud=False,
        allow_cloud_escalation=True,
    )
    # Private local file path + escalation enabled must STILL stay local
    private_alloc = resolve_role_allocation(
        "planner",
        config=cfg_local,
        complexity="complex",
        messages=[Message(role="user", content=r"Read C:\Users\ADMIN\bill.pdf and extract total")],
    )
    assert private_alloc.cloud is False

    # Non-private complex planning with explicit opt-in can escalate to cloud planner
    public_alloc = resolve_role_allocation(
        "planner",
        config=cfg_local,
        complexity="complex",
        messages=[Message(role="user", content="Compare specs of two open-source frameworks")],
    )
    assert public_alloc.cloud is True
    assert public_alloc.thinking is True

    # Executor uses deterministic non-thinking tool execution
    exec_alloc = resolve_role_allocation(
        "executor",
        config=cfg_local,
        complexity="complex",
        messages=[Message(role="user", content="Compare specs")],
    )
    assert exec_alloc.cloud is False
    assert exec_alloc.temperature == 0.0
    assert exec_alloc.thinking is False


def test_llama_llm_honors_thinking_repeat_penalty_think_tags_and_local_vision():
    raw_jpg = base64.b64encode(b"\xff\xd8\xff\xe0local-vis").decode("ascii")
    tool = [{"type": "function", "function": {"name": "root--browser--click", "parameters": {"type": "object", "properties": {}}}}]

    req_vis = ChatRequest(
        messages=[Message(role="user", content="Look at screen")],
        tools=tool,
        tool_choice="required",
        thinking=True,
        repeat_penalty=1.2,
        local_vision=True,
        extra_images=[{"mime_type": "image/jpeg", "data_base64": raw_jpg}],
    )
    payload_vis = _build_request(req_vis, stream=False)
    assert payload_vis["chat_template_kwargs"]["enable_thinking"] is True
    assert payload_vis["repeat_penalty"] == 1.2
    user_content = payload_vis["messages"][-1]["content"]
    assert isinstance(user_content, list)
    assert any(p.get("type") == "image_url" for p in user_content)

    # Text-only local backend (local_vision=False) must NOT receive image parts
    req_txt = ChatRequest(
        messages=[Message(role="user", content="Look at screen")],
        local_vision=False,
        extra_images=[{"mime_type": "image/jpeg", "data_base64": raw_jpg}],
    )
    payload_txt = _build_request(req_txt, stream=False)
    assert isinstance(payload_txt["messages"][-1]["content"], str)

    assert _abstract_response("<think>internal</think>Final Answer") == "Final Answer"
    assert _abstract_response("<thinking>internal</thinking>Final Answer") == "Final Answer"


@pytest.mark.asyncio
async def test_agent_loop_local_mode_forwards_screenshot_only_when_local_vision_enabled(monkeypatch):
    raw_jpg = base64.b64encode(b"\xff\xd8\xff\xe0local").decode("ascii")

    for lv_setting, expected_len in ((True, 1), (False, 0)):
        seen_imgs: list[Any] = []
        fake_mcp = FakeQuinceMCP({
            "root": [{"success": True, "children": [_tool_schema("root--browser")]}],
            "root--browser": [{
                "success": True,
                "was_category_call": True,
                "rtsi": {"state": "DECIDE", "max_hops": 6},
                "rtsi_screenshot": {"mime_type": "image/jpeg", "data_base64": raw_jpg},
                "children": [_tool_schema("root--browser--successful-termination")],
            }],
            "root--browser--successful-termination": [{
                "success": True,
                "terminate": True,
                "children": [],
                "message": "Done",
            }],
        })
        steps = iter([{"id": "c1", "name": "root--browser--successful-termination", "arguments": "{}"}])

        async def fake_llm(*, extra_images=None, **kwargs):
            if extra_images:
                seen_imgs.append(extra_images)
            return next(steps)

        monkeypatch.setattr(cp, "quince_mcp", fake_mcp)
        monkeypatch.setattr(cp, "get_llm_response", fake_llm)

        cfg = cp.VoicePipelineConfig(
            application="quince",
            mode="rtsi",
            cloud=False,
            local_vision=lv_setting,
        )
        await cp.agent_loop(messages=[Message(role="user", content="Open Amazon")], config=cfg)
        assert len(seen_imgs) == expected_len
