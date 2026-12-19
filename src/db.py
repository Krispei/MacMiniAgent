"""SQLite infrastructure: schema, connections and the transaction helper.

Only plumbing lives here. Queries belong in the feature modules (conversations,
semantic memory), which receive a `Database` instance.

Usage:
    db = Database()          # or Database(":memory:") in tests
    db.init()                # create file, apply schema (call once at startup)

    with db.transaction() as conn:   # commit on success, rollback on error
        conn.execute("INSERT ...")

    with db.connect() as conn:       # plain reads
        rows = conn.execute("SELECT ...").fetchall()
"""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = REPO_ROOT / "src" / "data" / "agent.db"

MEMORY = ":memory:"
BUSY_TIMEOUT_MS = 5000

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT 'New chat',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

-- One row per item of a conversation. `kind` separates what the UI renders
-- ('transcript') from what the model sees ('history'); `data` is the JSON item.
CREATE TABLE IF NOT EXISTS messages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id  TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    kind             TEXT NOT NULL CHECK (kind IN ('transcript', 'history')),
    seq              INTEGER NOT NULL,
    data             TEXT NOT NULL,
    UNIQUE (conversation_id, kind, seq)
);

CREATE TABLE IF NOT EXISTS semantic_memories (
    id          TEXT PRIMARY KEY,
    content     TEXT NOT NULL,
    embedding   BLOB,              -- float32 bytes (numpy .tobytes())
    created_at  TEXT NOT NULL,     -- ISO 8601, as today
    updated_at  TEXT NOT NULL
);

-- Email accounts. Passwords live in the macOS Keychain, never here.
CREATE TABLE IF NOT EXISTS email_accounts (
    id         TEXT PRIMARY KEY,
    label      TEXT NOT NULL UNIQUE,
    address    TEXT NOT NULL UNIQUE,
    provider   TEXT NOT NULL,
    username   TEXT NOT NULL,
    imap_host  TEXT NOT NULL,
    imap_port  INTEGER NOT NULL,
    smtp_host  TEXT NOT NULL,
    smtp_port  INTEGER NOT NULL,
    created_at REAL NOT NULL
);
"""

EMAIL_ACCOUNTS = """
-- Email accounts. Passwords live in the macOS Keychain, never here.
CREATE TABLE IF NOT EXISTS email_accounts (
    id         TEXT PRIMARY KEY,
    label      TEXT NOT NULL UNIQUE,
    address    TEXT NOT NULL UNIQUE,
    provider   TEXT NOT NULL,
    username   TEXT NOT NULL,
    imap_host  TEXT NOT NULL,
    imap_port  INTEGER NOT NULL,
    smtp_host  TEXT NOT NULL,
    smtp_port  INTEGER NOT NULL,
    created_at REAL NOT NULL
);
"""

# {from_version: sql that upgrades to from_version + 1}
MIGRATIONS: dict[int, str] = {1: EMAIL_ACCOUNTS}


class Database:
    def __init__(self, path: str | os.PathLike | None = None):
        self.path = str(path or os.getenv("AGENT_DB_PATH") or DEFAULT_DB_PATH)
        # An in-memory database vanishes when its connection closes, so it
        # keeps one open connection for its whole life.
        self._memory_conn: sqlite3.Connection | None = None

    # -- connections -------------------------------------------------------- #

    def _open(self) -> sqlite3.Connection:
        # check_same_thread=False so a connection may be used from the
        # asyncio.to_thread worker that server code hands it to.
        conn = sqlite3.connect(self.path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")  # per connection; off by default
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        return conn

    @contextmanager
    def connect(self):
        """Yield a connection. For reads; use transaction() to write."""
        if self.path == MEMORY:
            if self._memory_conn is None:
                self._memory_conn = self._open()
            yield self._memory_conn
            return
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        """Yield a connection; commit if the block succeeds, roll back if it raises."""
        with self.connect() as conn:
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def close(self):
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    # -- setup -------------------------------------------------------------- #

    def init(self):
        """Create the file/directory if needed and bring the schema up to date."""
        if self.path != MEMORY:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

        with self.connect() as conn:
            if self.path != MEMORY:
                conn.execute("PRAGMA journal_mode = WAL")  # persists in the file

            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema v{version} is newer than this code (v{SCHEMA_VERSION})"
                )

        if version == 0:
            # Fresh database (or one created before versioning): CREATE IF NOT EXISTS.
            with self.transaction() as conn:
                conn.executescript(SCHEMA)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return

        for v in range(version, SCHEMA_VERSION):
            with self.transaction() as conn:
                conn.executescript(MIGRATIONS[v])
                conn.execute(f"PRAGMA user_version = {v + 1}")
