"""SQLite persistence for UI conversations.

A conversation is a plain dict:
    {id, title, created_at, updated_at, transcript: list, history: list}
`transcript` is what the UI renders, `history` is what the model sees; each item
is stored as one JSON row in `messages`, ordered by `seq`.
"""

import json

from db import Database

KINDS = ("transcript", "history")

class ConversationStore:
    def __init__(self, database: Database):
        self.db = database

    def save(self, conv: dict) -> None:
        """Insert or fully replace a conversation, atomically."""

        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO conversations (id, title, created_at, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       title = excluded.title,
                       updated_at = excluded.updated_at""",
                (conv["id"], conv["title"], conv["created_at"], conv["updated_at"]),
            )
            
            conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv["id"],))
            rows = [
                (conv["id"], kind, seq, json.dumps(item, ensure_ascii=False))
                for kind in KINDS
                for seq, item in enumerate(conv.get(kind, []))
            ]
            conn.executemany(
                "INSERT INTO messages (conversation_id, kind, seq, data) VALUES (?, ?, ?, ?)",
                rows,
            )

    def load_all(self) -> list[dict]:
        """Every conversation, with its transcript and history."""
        with self.db.connect() as conn:

            convs = {}
            
            for row in conn.execute("SELECT * FROM conversations"):

                convs[row["id"]] = {
                    **dict(row), 
                    "transcript": [],
                    "history": [],
                }

            for row in conn.execute("SELECT conversation_id, kind, data FROM messages ORDER BY conversation_id, kind, seq"):
                convs[row["conversation_id"]][row["kind"]].append(json.loads(row["data"]))

        return list(convs.values())

    def delete(self, conv_id: str) -> None:
        """Delete a conversation; its messages go with it (ON DELETE CASCADE)."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
