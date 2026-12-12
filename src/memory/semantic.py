import uuid
import numpy as np
from datetime import datetime, timezone
from db import Database
from retrieval.BM25 import BM25Search
from retrieval.embed import embed_document
from retrieval.KNN import KNN

class MemoryNotFoundError(LookupError):
    pass


def _embedding_to_blob(embedding) -> bytes:
    return np.asarray(embedding, dtype=np.float32).tobytes()


def _blob_to_embedding(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


class SemanticMemory:
    def __init__(self, database: Database):
        self.database = database
        self.BM25index = BM25Search()

        self.BM25index.build(self._load_memories())

    def save(self, content: str):
        '''saves a memory into the semantic memory database + creates embedding

        memories are dicts with the following keys:
            - id: memory id
            - content: text memory content
            - created_at: date created
            - updated_at: date last updated

        Args:
            content: String text of memory content

        Returns:
            memory: dict with the following keys:
                - id (str): memory id
                - content (str): memory content
                - created_at (str): date created
                - updated_at (str): date updated
        '''

        embedding = embed_document(content=content, is_query=True)[0]
        now = datetime.now(timezone.utc).isoformat()

        memory = {
            "id": str(uuid.uuid4()),
            "content": content,
            "embedding": embedding,
            "created_at": now,
            "updated_at": now,
        }

        with self.database.transaction() as conn:
            conn.execute(
                "INSERT INTO semantic_memories (id, content, embedding, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (memory["id"], content, _embedding_to_blob(embedding), now, now),
            )

        self._rebuild_bm25()

        return self._strip_embedding_for_return(memories=[memory])

    def search(self, query: str, top_k=3) -> dict:
        '''Uses BM25 + embedding search to retrieve top_k relevant documents

        Args:
            query: text query to search for
            top_k: k number of documents requested. DEFAULT 3

        Returns:
            dict containing keys:
                BM25 (list): memory objects retrieved from BM25 search
                Vector seach (list): list of memory objects retrieved from vector search
        '''

        retrieved = {
            "BM25" : None,
            "Vector search": None
        }

        memories = self._load_memories()

        if not memories:
            return retrieved

        self.BM25index.build(memories)

        memories_BM25 = self.BM25index.search(query=query, top_k=top_k)
        memories_vector = self._vector_search(query=query, top_k=top_k, memories=memories)

        retrieved["BM25"] = self._strip_embedding_for_return(memories=memories_BM25)
        retrieved["Vector search"] = self._strip_embedding_for_return(memories=memories_vector)

        return retrieved


    def update(self, memory_id: str, content: str) -> dict:
        '''updates a memory's content given a memory id

        Args:
            memory_id : string memory id
            content : updated memory content

        Returns:
            updated memory (dict) with keys:
                - id (str): memory id
                - content (str): updated memory content
                - created_at (str): date created
                - updated_at (str): date updated
        '''

        if not self._exists(memory_id):
            raise MemoryNotFoundError(f"Memory id not found: {memory_id}")

        embedding = embed_document(content=content, is_query=True)[0]
        now = datetime.now(timezone.utc).isoformat()

        with self.database.transaction() as conn:
            cursor = conn.execute(
                "UPDATE semantic_memories SET content = ?, embedding = ?, updated_at = ? WHERE id = ?",
                (content, _embedding_to_blob(embedding), now, memory_id),
            )
            if cursor.rowcount == 0:
                raise MemoryNotFoundError(f"Memory id not found: {memory_id}")
            row = conn.execute(
                "SELECT id, content, created_at, updated_at FROM semantic_memories WHERE id = ?",
                (memory_id,),
            ).fetchone()

        self._rebuild_bm25()

        return dict(row)


    def delete(self, memory_id: str) -> bool:
        '''deletes a memory given a memory id

        Args:
            memory_id : string memory id

        Returns:
            True on success
        '''

        with self.database.transaction() as conn:
            cursor = conn.execute("DELETE FROM semantic_memories WHERE id = ?", (memory_id,))
            if cursor.rowcount == 0:
                raise MemoryNotFoundError(f"Memory id not found: {memory_id}")

        self._rebuild_bm25()

        return True

    def _vector_search(self, query: str, top_k: int, memories: list[dict]) -> list[dict]:
        ''' Performs vector search over the given memories

        Args:
            query: string query
            top_k: number of items to retrieve
            memories: list of UNFORMATTED memory objects (with embeddings) to search

        Returns:
            List[dict] list of UNFORMATTED memory objects
        '''

        #Handles Empty memory:
        if len(memories) == 0:
            return []

        ids = np.array([m["id"] for m in memories])
        embeddings = np.array([m["embedding"] for m in memories])

        query_embedding = embed_document(content=query, is_query=True)
        k_documents_idx = KNN(document_embeddings=embeddings, query_embedding=query_embedding, top_k=top_k)

        k_ids = set(ids[k_documents_idx].tolist())

        return [memory for memory in memories if memory['id'] in k_ids]


    def _load_memories(self) -> list[dict]:
        '''Private helper function: loads every memory (embedding as a float32 numpy array)

        Returns:
            list[Dict] with keys id, content, embedding, created_at, updated_at
        '''

        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT id, content, embedding, created_at, updated_at "
                "FROM semantic_memories ORDER BY created_at, rowid"
            ).fetchall()

        memories = []
        for row in rows:
            memory = dict(row)
            memory["embedding"] = _blob_to_embedding(memory["embedding"])
            memories.append(memory)

        return memories

    def _exists(self, memory_id: str) -> bool:
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM semantic_memories WHERE id = ?", (memory_id,)
            ).fetchone()
        return row is not None

    def _rebuild_bm25(self) -> None:
        """Rebuilds the in-memory BM25 index from the database"""

        with self.database.connect() as conn:
            rows = conn.execute("SELECT id, content FROM semantic_memories").fetchall()

        self.BM25index.build([dict(row) for row in rows])

    def _strip_embedding_for_return(self, memories: list[dict]) -> list[dict]:
        """Strips the embedding from the memory object. Used before sending the memory object to the LLM to prevent context bloat

        Args:
            memories: list[dict], list of unformatted memory objects

        Returns:
            list[dict], list of FORMATTED memory objects with embedding removed.
        """

        stripped = []

        for memory in memories:
            stripped.append({key: memory[key] for key in memory if key != "embedding"})

        return stripped
