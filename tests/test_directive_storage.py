from __future__ import annotations

from pathlib import Path
from typing import Any
from bson import ObjectId

import pytest

from src.schemas.ChatSchema import Message
from src.services.chat.chat_pipeline import VoicePipelineConfig, _run_conversational_turn, retrieve_context
from src.services.chat.directive_storage import (
    deterministic_to_third_person,
    parse_storage_directives,
    process_storage_directives,
    rewrite_to_third_person,
)


def test_parse_directives_ignores_emails_and_matches_explicit_tags():
    # Plain email address must NOT trigger @memory or @note
    plain = parse_storage_directives("Contact me at falakchudasama7766@gmail.com or foo@note.com")
    assert plain.targets == []

    # Explicit @memory with email & phone in same sentence
    mem = parse_storage_directives(
        "@memory Do remember my email id and phone number and store it somewhere safe in your memory: "
        "falakchudasama7766@gmail.com and +91 85916 93807"
    )
    assert mem.targets == ["memory"]
    assert "falakchudasama7766@gmail.com" in mem.cleaned_text
    assert "+91 85916 93807" in mem.cleaned_text
    assert "@memory" not in mem.cleaned_text.lower()

    # Combined @note and @memory case-insensitive
    both = parse_storage_directives("Save this @Note and @MEMORY: I work at Acme Corp.")
    assert both.targets == ["note", "memory"]


def test_deterministic_third_person_converts_exact_user_prompt():
    prompt = (
        "@memory Do remember my email id and phone number and store it somewhere safe in your memory: "
        "falakchudasama7766@gmail.com and +91 85916 93807"
    )
    out = deterministic_to_third_person(prompt)
    low = out.lower()
    assert "the user's" in low
    assert "my " not in low
    assert "falakchudasama7766@gmail.com" in out
    assert "+91 85916 93807" in out
    assert "remember" not in low


@pytest.mark.asyncio
async def test_rewrite_falls_back_when_llm_drops_email_or_uses_first_person():
    src = "Do remember my email id and phone number: falakchudasama7766@gmail.com and +91 85916 93807"

    async def leaky_llm(_msgs: list[Message]) -> dict[str, Any]:
        # Simulates a defective model dropping the phone number and keeping 'my'
        return {"choices": [{"message": {"content": '{"third_person": "My email is falakchudasama7766@gmail.com.", "note_title": "Email", "has_other_request": false}'}}]}

    res = await rewrite_to_third_person(src, llm_call=leaky_llm)
    assert res.used_llm is False
    assert "falakchudasama7766@gmail.com" in res.third_person_text
    assert "+91 85916 93807" in res.third_person_text
    assert "my " not in res.third_person_text.lower()
    assert "the user" in res.third_person_text.lower()


@pytest.mark.asyncio
async def test_process_storage_directives_saves_memory_and_note_in_third_person(monkeypatch, tmp_path: Path):
    saved_memories: list[tuple[str, bool]] = []
    inserted_notes: list[dict[str, Any]] = []
    indexed_notes: list[tuple[str, str, str]] = []

    class FakeDBMemory:
        async def add_one(self, memory: str, is_temporary: bool = True):
            saved_memories.append((memory, is_temporary))
            return {"memory_id": f"quince:memory:{len(saved_memories)}", "memory_number": len(saved_memories)}

        async def get_all(self):
            return [
                {"memory_id": f"quince:memory:{i+1}", "memory": m, "is_temporary": t}
                for i, (m, t) in enumerate(saved_memories)
            ]

    fake_db_mem = FakeDBMemory()
    monkeypatch.setattr("src.services.chat.directive_storage.get_app_db_memory", lambda _app: fake_db_mem)

    class FakeNotesColl:
        def insert_one(self, doc: dict[str, Any]):
            inserted_notes.append(doc)
            return type("Res", (), {"inserted_id": ObjectId()})()

    monkeypatch.setattr(
        "src.services.chat.directive_storage.get_db",
        lambda _app: {"notes": FakeNotesColl()},
    )
    monkeypatch.setattr(
        "src.services.chat.directive_storage.tiered_context.upsert_note",
        lambda *, application, note_id, title, content, metadata=None: indexed_notes.append((application, title, content)) or 1,
    )

    async def good_llm(_msgs: list[Message]) -> dict[str, Any]:
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"third_person": "The user\'s email ID is falakchudasama7766@gmail.com '
                            'and their phone number is +91 85916 93807.", '
                            '"note_title": "User Contact Details", '
                            '"has_other_request": false, "other_request": ""}'
                        )
                    }
                }
            ]
        }

    outcome = await process_storage_directives(
        user_text=(
            "@memory @note Do remember my email id and phone number and store it somewhere safe in your memory: "
            "falakchudasama7766@gmail.com and +91 85916 93807"
        ),
        application="quince",
        llm_call=good_llm,
        notes_dir=tmp_path,
    )

    assert outcome is not None
    assert outcome.targets == ["memory", "note"]
    assert saved_memories == [
        ("The user's email ID is falakchudasama7766@gmail.com and their phone number is +91 85916 93807.", False)
    ]
    assert len(inserted_notes) == 1
    assert inserted_notes[0]["title"] == "User Contact Details"
    assert len(indexed_notes) == 1
    assert indexed_notes[0][1] == "User Contact Details"
    md_file = tmp_path / "User Contact Details.md"
    assert md_file.exists()
    assert "falakchudasama7766@gmail.com" in md_file.read_text(encoding="utf-8")

    # Verify retrieve_context surfaces stored DBMemory into <USER_MEMORY>
    monkeypatch.setattr(
        "src.services.chat.chat_pipeline.get_app_db_memory",
        lambda _app: fake_db_mem,
    )
    monkeypatch.setattr(
        "src.services.chat.chat_pipeline.tiered_context.retrieve_tiered_context",
        lambda **kwargs: __import__("asyncio").sleep(0, result={"chat_chunks": [], "notes_chunks": [], "all_fused": []}),
    )
    ctx_msgs = await retrieve_context(
        text="What is my email id?",
        config=VoicePipelineConfig(application="quince", chat_id="c1", retrieve_chat=True, retrieve_notes=False),
    )
    sys_blob = "\n".join(str(m.content) for m in ctx_msgs if m.role == "system")
    assert "<USER_MEMORY>" in sys_blob
    assert "falakchudasama7766@gmail.com" in sys_blob


@pytest.mark.asyncio
async def test_turn_executes_directive_deterministically_without_agent_loop(monkeypatch, tmp_path: Path):
    saved_memories: list[str] = []
    monkeypatch.setattr("src.services.chat.directive_storage.QUINCE_NOTES_DIR", tmp_path)

    class FakeDBMem:
        async def add_one(self, memory: str, is_temporary: bool = True):
            saved_memories.append(memory)
            return {"memory_id": "quince:memory:1", "memory_number": 1}

        async def get_all(self):
            return []

    monkeypatch.setattr("src.services.chat.directive_storage.get_app_db_memory", lambda _a: FakeDBMem())
    monkeypatch.setattr("src.services.chat.chat_pipeline.get_app_db_memory", lambda _a: FakeDBMem())

    async def fake_llm_response(**_kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"third_person": "The user\'s email ID is falakchudasama7766@gmail.com '
                            'and their phone number is +91 85916 93807.", '
                            '"note_title": "Contact Info", '
                            '"has_other_request": false, "other_request": ""}'
                        )
                    }
                }
            ]
        }

    def fail_agent_loop(*_a, **_kw):
        raise AssertionError("agent_loop must NOT run for pure @memory directive")

    persisted_turns: list[tuple[str, str]] = []
    monkeypatch.setattr("src.services.chat.chat_pipeline.get_llm_response", fake_llm_response)
    monkeypatch.setattr("src.services.chat.chat_pipeline.agent_loop", fail_agent_loop)
    monkeypatch.setattr(
        "src.services.chat.chat_pipeline.tiered_context.append_chat_turn",
        lambda *, application, chat_id, user_text, assistant_text: persisted_turns.append((user_text, assistant_text)),
    )

    events = []
    async for ev in _run_conversational_turn(
        user_text=(
            "Do remember my email id and phone number and store it somewhere safe in your memory: "
            "@memory falakchudasama7766@gmail.com and +91 85916 93807"
        ),
        config=VoicePipelineConfig(application="quince", chat_id="chat_mem_1", mode="rtsi", synthesize_speech=False),
        messages=[],
        is_voice=False,
    ):
        events.append(ev)

    assert any(e.type == "memory.saved" for e in events)
    final_evt = [e for e in events if e.type == "llm.final"][-1]
    assert "Saved to memory:" in final_evt.data
    assert "The user's email ID is falakchudasama7766@gmail.com" in final_evt.data
    assert saved_memories == [
        "The user's email ID is falakchudasama7766@gmail.com and their phone number is +91 85916 93807."
    ]
    assert len(persisted_turns) == 1


@pytest.mark.asyncio
async def test_turn_saves_directive_and_continues_when_other_request_present(monkeypatch, tmp_path: Path):
    saved_memories: list[str] = []
    agent_goals: list[str] = []
    monkeypatch.setattr("src.services.chat.directive_storage.QUINCE_NOTES_DIR", tmp_path)

    class FakeDBMem:
        async def add_one(self, memory: str, is_temporary: bool = True):
            saved_memories.append(memory)
            return {"memory_id": "quince:memory:1", "memory_number": 1}

        async def get_all(self):
            return [
                {"memory_id": f"quince:memory:{i+1}", "memory": m, "is_temporary": False}
                for i, m in enumerate(saved_memories)
            ]

    monkeypatch.setattr("src.services.chat.directive_storage.get_app_db_memory", lambda _a: FakeDBMem())
    monkeypatch.setattr("src.services.chat.chat_pipeline.get_app_db_memory", lambda _a: FakeDBMem())
    monkeypatch.setattr(
        "src.services.chat.chat_pipeline.tiered_context.retrieve_tiered_context",
        lambda **kwargs: __import__("asyncio").sleep(0, result={"chat_chunks": [], "notes_chunks": [], "all_fused": []}),
    )

    async def fake_llm_response(**_kwargs):
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '{"third_person": "The user lives in Mumbai.", '
                            '"note_title": "User Location", '
                            '"has_other_request": true, "other_request": "What is the weather in Mumbai?"}'
                        )
                    }
                }
            ]
        }

    async def fake_agent_loop(*, messages, config, emit_event=None, await_user_handler=None, ledger=None):
        agent_goals.append(ledger.goal if ledger else "")
        return list(messages)

    async def fake_stream(*, messages, config, **_kwargs):
        yield "It is sunny in Mumbai."

    monkeypatch.setattr("src.services.chat.chat_pipeline.get_llm_response", fake_llm_response)
    monkeypatch.setattr("src.services.chat.chat_pipeline.agent_loop", fake_agent_loop)
    monkeypatch.setattr("src.services.chat.chat_pipeline.get_llm_response_stream", fake_stream)
    monkeypatch.setattr(
        "src.services.chat.chat_pipeline.tiered_context.append_chat_turn",
        lambda **_kwargs: None,
    )

    events = []
    async for ev in _run_conversational_turn(
        user_text="@memory I live in Mumbai. What is the weather in Mumbai?",
        config=VoicePipelineConfig(application="quince", chat_id="chat_mem_2", synthesize_speech=False),
        messages=[],
        is_voice=False,
    ):
        events.append(ev)

    assert saved_memories == ["The user lives in Mumbai."]
    assert agent_goals == ["What is the weather in Mumbai?"]
    assert any(e.type == "memory.saved" for e in events)
    assert [e for e in events if e.type == "llm.final"][-1].data == "It is sunny in Mumbai."

