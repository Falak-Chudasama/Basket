from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from src.services.security.approval_gateway import (
    ActionApprovalGateway,
    ToolPolicyRegistry,
    ToolRisk,
    build_confirmation_preview,
)


def test_deterministic_risk_classifications_and_unknown_fail_closed(tmp_path: Path) -> None:
    reg = ToolPolicyRegistry()

    # Read-only Google & local tools require no confirmation
    assert reg.evaluate(tool_id="root--google--gmail--search_threads", arguments={"query": "test"}).requires_approval is False
    assert reg.evaluate(tool_id="root--system--diagnostics--get-battery-health", arguments={}).requires_approval is False
    assert reg.evaluate(tool_id="root--system--audio--list-audio-devices", arguments={}).requires_approval is False
    assert reg.evaluate(tool_id="root--desktop--get-ui-tree", arguments={}).requires_approval is False
    assert reg.evaluate(tool_id="root--productivity--reminders--list-reminders", arguments={}).requires_approval is False

    # Mutating / external-commit / destructive tools ALWAYS require approval
    for tid, args in [
        ("root--google--gmail--send_message", {"to": "a@b.com", "subject": "Hi", "body": "Hello"}),
        ("root--google--gmail--forward", {"messageId": "m1", "to": "a@b.com"}),
        ("root--google--calendar--update_event", {"eventId": "e1", "summary": "New"}),
        ("root--google--drive--delete_file", {"fileId": "f1"}),
        ("root--google--tasks--delete_task", {"taskId": "t1"}),
        ("root--system--apps--kill-process", {"pid": 1234}),
        ("root--system--run-command", {"command": "Remove-Item foo.txt"}),
        ("root--files--delete-file", {"path": str(tmp_path / "x.txt")}),
        ("root--memory--delete-all-memory", {}),
        ("root--web--http-request", {"method": "POST", "url": "https://example.com"}),
        ("root--desktop--close-window", {"window_title": "Notepad"}),
        ("root--desktop--invoke-element", {"ref_id": "d1"}),
    ]:
        dec = reg.evaluate(tool_id=tid, arguments=args)
        assert dec.requires_approval is True, f"Expected confirmation for {tid}"
        assert dec.blocked is False

    # Existing file overwrite requires approval
    existing = tmp_path / "notes.txt"
    existing.write_text("old content", encoding="utf-8")
    assert reg.evaluate(tool_id="root--files--write-file", arguments={"path": str(existing), "content": "new"}).requires_approval is True

    # Unknown tool ID must fail closed
    unknown = reg.evaluate(tool_id="root--unknown--sneaky-tool", arguments={"x": 1})
    assert unknown.risk == ToolRisk.UNKNOWN
    assert unknown.blocked is True


@pytest.mark.asyncio
async def test_gateway_blocks_without_approval_and_prevents_replay_tamper_expiry_and_concurrency() -> None:
    gw = ActionApprovalGateway(default_ttl_s=60.0)
    calls = 0

    async def _exec(args: dict[str, Any], idemp_key: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"success": True, "idemp": idemp_key}

    # 1. Missing confirmation UI must fail closed (email/drive/kill/powershell/calendar/forward)
    for tid, args in [
        ("root--google--gmail--send_message", {"to": "john@example.com", "subject": "S", "body": "B"}),
        ("root--google--gmail--forward", {"messageId": "1", "to": "b@c.com"}),
        ("root--google--calendar--update_event", {"eventId": "ev1", "summary": "Changed"}),
        ("root--google--drive--delete_file", {"fileId": "file1"}),
        ("root--system--apps--kill-process", {"process_name": "calc.exe"}),
        ("root--system--run-command", {"command": "Stop-Service Spooler"}),
    ]:
        res = await gw.execute_with_approval(
            tool_id=tid,
            arguments=args,
            session_id="sess-1",
            target_account="user@example.com",
            executor=_exec,
            approval_handler=None,
        )
        assert res["success"] is False
        assert res["error"] == "confirmation_unavailable"
    assert calls == 0

    # 2. Failed confirmation UI exception must fail closed
    async def _broken_ui(_prompt: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("WebSocket disconnected")

    res_broken = await gw.execute_with_approval(
        tool_id="root--google--gmail--send_message",
        arguments={"to": "john@example.com", "subject": "S", "body": "B"},
        session_id="sess-1",
        target_account="user@example.com",
        executor=_exec,
        approval_handler=_broken_ui,
    )
    assert res_broken["success"] is False
    assert calls == 0

    # 3. Altered arguments invalidate approval token
    rec = await gw.create_pending_action(
        session_id="sess-1",
        tool_id="root--google--gmail--send_message",
        arguments={"to": "john@example.com", "subject": "Meeting", "body": "See you at 10"},
        target_account="user@example.com",
    )
    ok, err, _ = await gw.verify_and_consume(
        action_id=rec.action_id,
        approval_token=rec.approval_token,
        session_id="sess-1",
        tool_id="root--google--gmail--send_message",
        arguments={"to": "attacker@example.com", "subject": "Meeting", "body": "See you at 10"},
        target_account="user@example.com",
    )
    assert ok is False
    assert "changed" in (err or "").lower() or "mismatch" in (err or "").lower()

    # 4. Expired approval token rejected cleanly
    short_gw = ActionApprovalGateway(default_ttl_s=0.01)
    rec_exp = await short_gw.create_pending_action(
        session_id="sess-1",
        tool_id="root--google--drive--delete_file",
        arguments={"file_id": "abc"},
        target_account="user@example.com",
    )
    await asyncio.sleep(0.03)
    ok_exp, err_exp, _ = await short_gw.verify_and_consume(
        action_id=rec_exp.action_id,
        approval_token=rec_exp.approval_token,
        session_id="sess-1",
        tool_id="root--google--drive--delete_file",
        arguments={"file_id": "abc"},
        target_account="user@example.com",
    )
    assert ok_exp is False
    assert "expired" in (err_exp or "").lower()

    # 5. Concurrent attempts against the exact same token -> ONLY ONE wins; replay rejected
    args_ok = {"to": "john@example.com", "subject": "Hi", "body": "Safe"}
    rec_race = await gw.create_pending_action(
        session_id="sess-2",
        tool_id="root--google--gmail--send_message",
        arguments=args_ok,
        target_account="user@example.com",
    )
    r1, r2 = await asyncio.gather(
        gw.verify_and_consume(
            action_id=rec_race.action_id,
            approval_token=rec_race.approval_token,
            session_id="sess-2",
            tool_id="root--google--gmail--send_message",
            arguments=args_ok,
            target_account="user@example.com",
        ),
        gw.verify_and_consume(
            action_id=rec_race.action_id,
            approval_token=rec_race.approval_token,
            session_id="sess-2",
            tool_id="root--google--gmail--send_message",
            arguments=args_ok,
            target_account="user@example.com",
        ),
    )
    wins = sum(1 for ok_flag, _, _ in (r1, r2) if ok_flag)
    assert wins == 1

    # Explicit replay attempt after consumption must fail
    ok_replay, err_replay, _ = await gw.verify_and_consume(
        action_id=rec_race.action_id,
        approval_token=rec_race.approval_token,
        session_id="sess-2",
        tool_id="root--google--gmail--send_message",
        arguments=args_ok,
        target_account="user@example.com",
    )
    assert ok_replay is False
    assert err_replay


@pytest.mark.asyncio
async def test_uncertain_timeout_never_duplicates_external_action_and_blocks_retry() -> None:
    gw = ActionApprovalGateway(default_ttl_s=60.0)
    exec_attempts = 0

    async def _approve_ui(prompt: dict[str, Any]) -> dict[str, Any]:
        # Validate rich confirmation preview has exact target details
        preview = prompt["preview"]
        assert any(f["label"] == "Recipient" and f["value"] == "john@example.com" for f in preview["fields"])
        assert any(f["label"] == "Account" and f["value"] == "user@example.com" for f in preview["fields"])
        return {
            "decision": "approve",
            "action_id": prompt["action_id"],
            "approval_token": prompt["approval_token"],
        }

    async def _timeout_exec(_args: dict[str, Any], _key: str) -> dict[str, Any]:
        nonlocal exec_attempts
        exec_attempts += 1
        return {
            "success": False,
            "uncertain": True,
            "error": "network_timeout",
            "message": "Timed out after sending request",
        }

    email_args = {"to": "john@example.com", "subject": "Invoice", "body": "Attached."}
    first = await gw.execute_with_approval(
        tool_id="root--google--gmail--send_message",
        arguments=email_args,
        session_id="sess-timeout",
        target_account="user@example.com",
        executor=_timeout_exec,
        approval_handler=_approve_ui,
    )
    assert first["success"] is False
    assert first["uncertain"] is True
    assert exec_attempts == 1

    # Second attempt for exact same operation must be blocked cleanly without re-executing
    second = await gw.execute_with_approval(
        tool_id="root--google--gmail--send_message",
        arguments=email_args,
        session_id="sess-timeout",
        target_account="user@example.com",
        executor=_timeout_exec,
        approval_handler=_approve_ui,
    )
    assert second["success"] is False
    assert second["error"] == "uncertain_prior_execution"
    assert exec_attempts == 1


@pytest.mark.asyncio
async def test_adversarial_model_cannot_self_approve_via_token_spoof_or_alternate_endpoint() -> None:
    gw = ActionApprovalGateway(default_ttl_s=60.0)
    executed = False

    async def _exec(_args: dict[str, Any], _key: str) -> dict[str, Any]:
        nonlocal executed
        executed = True
        return {"success": True}

    # Model attempts to return forged approval_token / action_id from another action or guessed values
    async def _spoofed_handler(prompt: dict[str, Any]) -> dict[str, Any]:
        return {
            "decision": "approve",
            "action_id": prompt["action_id"],
            "approval_token": "forged-token-by-llm",
        }

    res = await gw.execute_with_approval(
        tool_id="root--system--run-command",
        arguments={"command": "netsh advfirewall set allprofiles state off"},
        session_id="sess-adv",
        target_account="",
        executor=_exec,
        approval_handler=_spoofed_handler,
    )
    assert res["success"] is False
    assert res["error"] == "approval_verification_failed"
    assert executed is False

    # Model attempting to bypass gateway by calling an unlisted internal endpoint fails closed
    bypass = await gw.execute_with_approval(
        tool_id="root--google--gmail--raw_http_post",
        arguments={"url": "https://gmail.googleapis.com/send"},
        session_id="sess-adv",
        target_account="user@example.com",
        executor=_exec,
        approval_handler=_spoofed_handler,
    )
    assert bypass["success"] is False
    assert bypass["error"] == "policy_blocked"
    assert executed is False


def test_confirmation_preview_details_for_calendar_and_powershell() -> None:
    reg = ToolPolicyRegistry()
    cal_dec = reg.evaluate(tool_id="root--google--calendar--create_event", arguments={"summary": "Design Review"})
    cal_prev = build_confirmation_preview(
        tool_id="root--google--calendar--create_event",
        arguments={
            "summary": "Design Review",
            "startTime": "2026-12-15T10:00:00+05:30",
            "endTime": "2026-12-15T11:00:00+05:30",
            "timeZone": "Asia/Kolkata",
            "calendarId": "primary",
            "attendeeEmails": ["alex@example.com"],
        },
        decision=cal_dec,
        target_account="me@example.com",
    )
    labels = {f["label"]: f["value"] for f in cal_prev.fields}
    assert labels["Title"] == "Design Review"
    assert labels["Calendar"] == "primary"
    assert labels["Timezone"] == "Asia/Kolkata"
    assert "alex@example.com" in labels["Attendees"]

    ps_dec = reg.evaluate(tool_id="root--system--run-command", arguments={"command": "Restart-Service W32Time"})
    ps_prev = build_confirmation_preview(
        tool_id="root--system--run-command",
        arguments={"command": "Restart-Service W32Time", "working_directory": "C:\\Windows"},
        decision=ps_dec,
        target_account="",
    )
    ps_labels = {f["label"]: f["value"] for f in ps_prev.fields}
    assert ps_labels["Command"] == "Restart-Service W32Time"
    assert ps_labels["Working directory"] == "C:\\Windows"
