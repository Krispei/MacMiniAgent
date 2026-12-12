import sqlite3

import pytest

from db import Database, SCHEMA_VERSION


@pytest.fixture
def db():
    d = Database(":memory:")
    d.init()
    yield d
    d.close()


def test_init_is_idempotent_and_sets_version(db):
    db.init()
    with db.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_transaction_commits(db):
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES ('a', 't', 1, 1)")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 1


def test_transaction_rolls_back_on_error(db):
    with pytest.raises(ValueError):
        with db.transaction() as conn:
            conn.execute("INSERT INTO conversations VALUES ('a', 't', 1, 1)")
            raise ValueError
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


def test_foreign_key_enforced_and_cascades(db):
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO messages (conversation_id, kind, seq, data) VALUES ('nope','history',0,'{}')"
            )
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES ('a', 't', 1, 1)")
        conn.execute(
            "INSERT INTO messages (conversation_id, kind, seq, data) VALUES ('a','history',0,'{}')"
        )
        conn.execute("DELETE FROM conversations WHERE id = 'a'")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_unique_position_per_conversation_and_kind(db):
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES ('a', 't', 1, 1)")
        conn.execute(
            "INSERT INTO messages (conversation_id, kind, seq, data) VALUES ('a','history',0,'{}')"
        )
        # same seq under a different kind is fine
        conn.execute(
            "INSERT INTO messages (conversation_id, kind, seq, data) VALUES ('a','transcript',0,'{}')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO messages (conversation_id, kind, seq, data) VALUES ('a','history',0,'{}')"
            )


def test_file_database_uses_wal_and_creates_directory(tmp_path):
    d = Database(tmp_path / "nested" / "x.db")
    d.init()
    with d.connect() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
