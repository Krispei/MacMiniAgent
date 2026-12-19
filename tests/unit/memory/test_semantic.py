import numpy as np
import pytest

import memory.semantic as semantic
from db import Database
from memory.semantic import MemoryNotFoundError, SemanticMemory


def fake_embed(content, is_query=True):
    """Deterministic 8-dim embedding from the text, so no model server is needed."""
    rng = np.random.default_rng(abs(hash(content)) % (2**32))
    return [rng.standard_normal(8).tolist()]


@pytest.fixture
def mem(monkeypatch):
    monkeypatch.setattr(semantic, "embed_document", fake_embed)
    db = Database(":memory:")
    db.init()
    yield SemanticMemory(database=db)
    db.close()


def test_save_returns_memory_without_embedding(mem):
    [saved] = mem.save("the cat sat on the mat")
    assert set(saved) == {"id", "content", "created_at", "updated_at"}
    assert saved["content"] == "the cat sat on the mat"


def test_embedding_roundtrips_through_the_database(mem):
    mem.save("remember this")
    [row] = mem._load_memories()
    assert np.allclose(row["embedding"], fake_embed("remember this")[0], atol=1e-6)


def test_search_finds_saved_memory(mem):
    # BM25 scores a term 0 or less when it appears in half the corpus or more,
    # so use a few documents where "cat" is rare.
    mem.save("the cat sat on the mat")
    mem.save("quarterly revenue grew")
    mem.save("deploy finished without errors")
    result = mem.search("cat", top_k=1)
    assert [m["content"] for m in result["BM25"]] == ["the cat sat on the mat"]
    assert len(result["Vector search"]) == 1


def test_search_empty_memory(mem):
    assert mem.search("anything") == {"BM25": None, "Vector search": None}


def test_update_changes_content_and_search_index(mem):
    [saved] = mem.save("old text")
    mem.save("quarterly revenue grew")
    mem.save("deploy finished without errors")
    updated = mem.update(saved["id"], "brand new words")
    assert updated["content"] == "brand new words"
    assert updated["created_at"] == saved["created_at"]
    assert updated["updated_at"] >= saved["updated_at"]
    assert mem.search("brand", top_k=1)["BM25"][0]["id"] == saved["id"]


def test_delete_removes_memory(mem):
    [saved] = mem.save("temporary")
    assert mem.delete(saved["id"]) is True
    assert mem._load_memories() == []


def test_update_and_delete_unknown_id_raise(mem):
    with pytest.raises(MemoryNotFoundError):
        mem.update("missing", "x")
    with pytest.raises(MemoryNotFoundError):
        mem.delete("missing")
