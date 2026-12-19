import pytest

from db import Database
from memory.conversations import ConversationStore


@pytest.fixture
def store():
    db = Database(":memory:")
    db.init()
    yield ConversationStore(db)
    db.close()


def conv(id="c1", **over):
    base = {
        "id": id, "title": "Hello", "created_at": 1.0, "updated_at": 2.0,
        "transcript": [{"role": "user", "text": "hi"}, {"role": "assistant", "events": [{"type": "text", "text": "é ☃"}]}],
        "history": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}],
    }
    return {**base, **over}


def test_roundtrip_preserves_order_and_content(store):
    store.save(conv())
    [loaded] = store.load_all()
    assert loaded == conv()


def test_save_replaces_existing_conversation(store):
    store.save(conv())
    store.save(conv(title="Renamed", updated_at=5.0, history=[{"role": "user", "content": "only"}]))
    [loaded] = store.load_all()
    assert loaded["title"] == "Renamed"
    assert loaded["updated_at"] == 5.0
    assert loaded["history"] == [{"role": "user", "content": "only"}]
    assert len(loaded["transcript"]) == 2


def test_delete_removes_messages_too(store):
    store.save(conv("a"))
    store.save(conv("b"))
    store.delete("a")
    assert [c["id"] for c in store.load_all()] == ["b"]
    with store.db.connect() as c:
        assert c.execute("SELECT count(*) FROM messages WHERE conversation_id='a'").fetchone()[0] == 0
