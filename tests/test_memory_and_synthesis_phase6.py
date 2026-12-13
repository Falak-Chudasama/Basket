from __future__ import annotations

import asyncio
from typing import Any

import pytest

from src.schemas.ChatSchema import Message
from src.services.chat.chat_pipeline import summarize_agent_actions
from src.services.chat.task_ledger import TaskLedger
from src.services.context.tiered_context import (
    TieredContextManager,
    scrub_credentials_for_memory,
)


def test_scrub_credentials_blocks_passwords_otps_cards_and_tokens():
    sample = (
        "My password: SuperSecret99!, OTP is 482910, card 4111-2222-3333-4444 cvv=731, "
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9, key=AIzaSyDummyKey1234567890abcd"
    )
    cleaned = scrub_credentials_for_memory(sample)
    assert "SuperSecret99!" not in cleaned
    assert "482910" not in cleaned
    assert "4111-2222-3333-4444" not in cleaned
    assert "731" not in cleaned
    assert "eyJhbGci" not in cleaned
    assert "AIzaSyDummy" not in cleaned
    assert "[REDACTED" in cleaned


@pytest.mark.asyncio
async def test_tiered_context_isolates_conversations_and_scrubs_secrets(monkeypatch):
    mgr = TieredContextManager()
    indexed_docs: list[tuple[list[str], list[dict[str, Any]]]] = []
    purged_apps: list[str] = []

    def fake_bulk_add_vdb(*, memory_ids, documents, metadatas, session_id=None, memory_type=None):
        indexed_docs.append((list(documents), list(metadatas)))

    def fake_bulk_upsert_bm25(*, ids, documents, metadatas):
        return None

    def fake_purge(app):
        purged_apps.append(app)

    def fake_query_vdb(*, query, n_result=5, metadata_filter=None):
        chat_id = (metadata_filter or {}).get("chat_id", "")
        # Simulate dirty cross-chat store candidate plus matching chat candidate
        return [
            {"id": "other", "document": "Other chat private note", "metadata": {"application": "quince", "chat_id": "chat_other"}, "distance": 0.1},
            {"id": "mine", "document": "Current chat topic", "metadata": {"application": "quince", "chat_id": chat_id}, "distance": 0.2},
        ]

    monkeypatch.setattr(mgr.volatile_vectordb, "bulk_add_memories", fake_bulk_add_vdb)
    monkeypatch.setattr(mgr.volatile_bm25, "bulk_upsert", fake_bulk_upsert_bm25)
    monkeypatch.setattr(mgr, "_purge_volatile_for_app", fake_purge)
    monkeypatch.setattr(mgr.volatile_vectordb, "query_memory", fake_query_vdb)
    monkeypatch.setattr(mgr.volatile_bm25, "search", lambda **kw: [])
    monkeypatch.setattr("src.services.context.tiered_context.get_db", lambda *a, **kw: type("FakeDB", (), {"__getitem__": lambda s, k: type("Coll", (), {"find_one": lambda *a, **kw: None, "update_one": lambda *a, **kw: type("R", (), {"matched_count": 1})()})()})())

    res = await mgr.retrieve_tiered_context(
        query="topic",
        application="quince",
        chat_id="chat_1",
        retrieve_chat=True,
        retrieve_notes=False,
    )
    assert len(res["chat_chunks"]) == 1
    assert res["chat_chunks"][0]["metadata"]["chat_id"] == "chat_1"

    # Switching chat via append_chat_turn without prior retrieve_chat still purges & scrubs
    mgr.append_chat_turn(
        application="quince",
        chat_id="chat_2",
        user_text="otp=991122 remember my project deadline",
        assistant_text="Noted your deadline.",
    )
    assert "quince" in purged_apps
    assert mgr._active_fruit_chats["quince"] == "chat_2"
    flat_docs = "\n".join(d for docs, _ in indexed_docs for d in docs)
    assert "991122" not in flat_docs
    assert "project deadline" in flat_docs


def test_ledger_backed_final_synthesis_reports_partial_and_sources_honestly():
    ledger = TaskLedger(goal="Find FastAPI latest version on pypi.org and check license")
    ledger.record_tool_step(
        step=1,
        tool_id="root--browser--open-tab",
        arguments={"url": "https://pypi.org/project/fastapi/"},
        tool_result={
            "success": True,
            "result": {"url": "https://pypi.org/project/fastapi/", "text": "fastapi 0.115.6"},
        },
    )
    ledger.add_fact("Latest stable version on PyPI is 0.115.6", "https://pypi.org/project/fastapi/")
    ledger.budget_exhausted_reason = "Reached model-call budget before reading license section."
    ledger.unresolved_dependencies = ["t2: Verify license text (pending)"]

    final_msgs = summarize_agent_actions(
        [],
        [Message(role="user", content="Find FastAPI latest version on pypi.org and check license")],
        ledger=ledger,
    )
    sys_prompt = str(final_msgs[-1].content)
    assert "https://pypi.org/project/fastapi/" in sys_prompt
    assert "0.115.6" in sys_prompt
    assert "Reached model-call budget" in sys_prompt
    assert "Pending / Unexecuted Steps" in sys_prompt
    assert "never fabricate" in sys_prompt.lower()
