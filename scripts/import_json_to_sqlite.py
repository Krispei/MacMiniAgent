"""One-off import of the old JSON files into the SQLite database.

    python3 scripts/import_json_to_sqlite.py            # import
    python3 scripts/import_json_to_sqlite.py --dry-run  # just report counts

Safe to re-run: memories and conversations that already exist (by id) are skipped.
The JSON files are left untouched, so they remain a backup.
"""

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from db import Database  # noqa: E402
from memory.conversations import ConversationStore  # noqa: E402
from memory.semantic import _embedding_to_blob  # noqa: E402

DATA_DIR = REPO_ROOT / "src" / "memory" / "data"


def import_semantic(db: Database, path: Path, dry_run: bool) -> tuple[int, int]:
    if not path.exists() or path.stat().st_size == 0:
        return 0, 0
    memories = json.loads(path.read_text(encoding="utf-8"))
    added = skipped = 0
    with db.transaction() as conn:
        for m in memories:
            exists = conn.execute(
                "SELECT 1 FROM semantic_memories WHERE id = ?", (m["id"],)
            ).fetchone()
            if exists:
                skipped += 1
                continue
            added += 1
            if not dry_run:
                conn.execute(
                    "INSERT INTO semantic_memories (id, content, embedding, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (m["id"], m["content"], _embedding_to_blob(m["embedding"]),
                     m["created_at"], m["updated_at"]),
                )
    return added, skipped


def import_conversations(db: Database, directory: Path, dry_run: bool) -> tuple[int, int]:
    store = ConversationStore(db)
    existing = {c["id"] for c in store.load_all()}
    added = skipped = 0
    for path in sorted(directory.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["id"] in existing:
            skipped += 1
            continue
        added += 1
        if not dry_run:
            store.save({
                "id": data["id"],
                "title": data.get("title", "New chat"),
                "created_at": data.get("created_at"),
                "updated_at": data.get("updated_at", data.get("created_at")),
                "transcript": data.get("transcript", []),
                "history": data.get("history", []),
            })
    return added, skipped


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--db", help="database path (default: the app's database)")
    args = parser.parse_args()

    db = Database(args.db)
    db.init()
    print(f"Database: {db.path}{'  (dry run)' if args.dry_run else ''}")

    added, skipped = import_semantic(db, DATA_DIR / "semantic.json", args.dry_run)
    print(f"semantic memories: {added} imported, {skipped} already present")

    added, skipped = import_conversations(db, DATA_DIR / "conversations", args.dry_run)
    print(f"conversations:     {added} imported, {skipped} already present")


if __name__ == "__main__":
    main()
