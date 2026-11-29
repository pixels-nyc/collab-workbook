"""Hermetic tests for box.core.thread_store (parallel harness conversation isolation)."""
from __future__ import annotations

from box.core.thread_store import ThreadStore


def test_bind_resume_isolate_and_forget(tmp_path):
    db = tmp_path / "threads.db"
    store = ThreadStore(db)

    store.bind("pixos:main", site="gemini", chat_id="chat-aaa", turn_count=2)
    store.bind("pixos:feat-box", site="gemini", chat_id="chat-bbb", turn_count=5)

    # Persists across fresh ThreadStore instance and isolates by thread_key
    s2 = ThreadStore(db)
    assert s2.get("pixos:main", site="gemini")["chat_id"] == "chat-aaa"
    assert s2.get("pixos:feat-box", site="gemini")["chat_id"] == "chat-bbb"
    assert len(s2.list_threads(site="gemini")) == 2

    # Updating turns preserves isolation
    s2.bind("pixos:main", site="gemini", chat_id="chat-aaa", turn_count=4)
    assert s2.get("pixos:main", site="gemini")["turn_count"] == 4
    assert s2.get("pixos:feat-box", site="gemini")["turn_count"] == 5

    assert s2.forget("pixos:main", site="gemini") is True
    assert s2.get("pixos:main", site="gemini") is None
