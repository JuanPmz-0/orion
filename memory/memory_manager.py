"""
memory/memory_manager.py — Memory Manager v2

Ponto 3: Memória Vetorial completa
  - Embeddings via sentence-transformers (local, offline)
  - ChromaDB como vector store principal
  - Fallback: SQLite FTS5 se ChromaDB não disponível
  - Recuperação híbrida: semântica + keyword + recência + importância
  - Compressão inteligente de memória por frequência
  - Priorização por relevância com salience score
  - Contradiction resolution com confidence
"""

from __future__ import annotations
import asyncio
import hashlib
import json
import math
import sqlite3
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from config.settings import OrionSettings
from utils.logger import get_logger

logger = get_logger("orion.memory")


def salience_score(
    importance: float,
    access_count: int,
    last_accessed_iso: str,
    created_at_iso: str,
    success_correlation: float = 0.0,
    emotional_valence: float = 0.0,
) -> float:
    try:
        last = datetime.fromisoformat(last_accessed_iso.rstrip("Z"))
        hours = max(
            0, (datetime.now(timezone.utc).replace(tzinfo=None) - last).total_seconds() / 3600
        )
        recency = math.exp(-0.004 * hours)
    except Exception:
        recency = 0.5
    recurrence = min(0.3, math.log1p(access_count) * 0.08)
    emotion = abs(emotional_valence) * 0.1
    raw = importance * 0.45 + recency * 0.25 + recurrence + success_correlation * 0.1 + emotion
    return max(0.0, min(1.0, raw))


class ShortTermMemory:
    def __init__(self, ttl: int = 3600, capacity: int = 2048):
        self._store: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._ttl = ttl
        self._cap = capacity

    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        expires = time.time() + (ttl or self._ttl)
        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = (value, expires)
        if len(self._store) > self._cap:
            self._store.popitem(last=False)

    def get(self, key: str) -> Optional[Any]:
        if e := self._store.get(key):
            v, exp = e
            if time.time() < exp:
                self._store.move_to_end(key)
                return v
            del self._store[key]
        return None

    def get_all(self) -> dict:
        now = time.time()
        return {k: v for k, (v, exp) in self._store.items() if now < exp}

    def evict_expired(self) -> int:
        now = time.time()
        expired = [k for k, (_, exp) in self._store.items() if now >= exp]
        for k in expired:
            del self._store[k]
        return len(expired)

    def clear(self) -> None:
        self._store.clear()


_EPISODIC_SQL = """
CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY, event TEXT NOT NULL, content TEXT NOT NULL,
    session_id TEXT, tags TEXT DEFAULT '[]', metadata TEXT DEFAULT '{}',
    importance REAL DEFAULT 0.5, success_correlation REAL DEFAULT 0.0,
    emotional_valence REAL DEFAULT 0.0,
    access_count INTEGER DEFAULT 0, last_accessed TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ep_created ON episodes(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ep_importance ON episodes(importance DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    content, event, tags, content='episodes', content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS ep_ai AFTER INSERT ON episodes BEGIN
    INSERT INTO episodes_fts(rowid,content,event,tags) VALUES(new.rowid,new.content,new.event,new.tags);
END;
CREATE TRIGGER IF NOT EXISTS ep_ad AFTER DELETE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts,rowid,content,event,tags) VALUES('delete',old.rowid,old.content,old.event,old.tags);
END;
"""

_LONGTERM_SQL = """
CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY, category TEXT, key TEXT, value TEXT,
    confidence REAL DEFAULT 0.8, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS preferences (
    id TEXT PRIMARY KEY, key TEXT UNIQUE, value TEXT,
    confidence REAL DEFAULT 0.8, source TEXT DEFAULT 'user',
    updated_at TEXT, history TEXT DEFAULT '[]'
);
"""


class EpisodicStore:
    def __init__(self, db_path: Path):
        self._conn: Optional[sqlite3.Connection] = None
        self.db_path = db_path
        self._fts = False

    def open(self) -> None:
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA cache_size=10000")
        try:
            self._conn.executescript(_EPISODIC_SQL)
            self._fts = True
        except sqlite3.OperationalError:
            simple = "\n".join(
                l
                for l in _EPISODIC_SQL.splitlines()
                if not any(k in l for k in ["fts5", "episodes_fts", "TRIGGER"])
            )
            self._conn.executescript(simple)
        self._conn.commit()

    def store(
        self,
        entry_id: str,
        event: str,
        content: str,
        session_id: Optional[str] = None,
        tags: Optional[list] = None,
        importance: float = 0.5,
        success_correlation: float = 0.0,
        emotional_valence: float = 0.0,
    ) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        self._conn.execute(
            "INSERT OR REPLACE INTO episodes"
            "(id,event,content,session_id,tags,importance,success_correlation,"
            "emotional_valence,access_count,last_accessed,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,0,?,?)",
            (
                entry_id,
                event,
                content,
                session_id,
                json.dumps(tags or []),
                importance,
                success_correlation,
                emotional_valence,
                now,
                now,
            ),
        )
        self._conn.commit()

    def touch(self, entry_id: str, success: bool = False) -> None:
        boost = 0.04 if success else 0.0
        self._conn.execute(
            "UPDATE episodes SET access_count=access_count+1,"
            "last_accessed=?,importance=MIN(1.0,importance+?) WHERE id=?",
            (datetime.now(timezone.utc).replace(tzinfo=None).isoformat(), boost, entry_id),
        )
        self._conn.commit()

    def search_fts(self, query: str, limit: int = 10) -> list[dict]:
        if not self._fts:
            return self.search_keyword(query, limit)
        try:
            rows = self._conn.execute(
                "SELECT e.* FROM episodes e"
                " JOIN episodes_fts f ON e.rowid=f.rowid"
                " WHERE episodes_fts MATCH ? ORDER BY rank LIMIT ?",
                (query, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return self.search_keyword(query, limit)

    def search_keyword(self, query: str, limit: int = 10) -> list[dict]:
        p = f"%{query.lower()}%"
        rows = self._conn.execute(
            "SELECT * FROM episodes WHERE LOWER(content) LIKE ? OR LOWER(tags) LIKE ?"
            " ORDER BY importance DESC, created_at DESC LIMIT ?",
            (p, p, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def search_recent(self, limit: int = 20, hours: int = 48) -> list[dict]:
        since = (
            datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
        ).isoformat()
        rows = self._conn.execute(
            "SELECT * FROM episodes WHERE created_at>? ORDER BY created_at DESC LIMIT ?",
            (since, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_similar(self, prefix: str, days: int = 30) -> int:
        since = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)).isoformat()
        r = self._conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE content LIKE ? AND created_at>?",
            (f"{prefix[:60]}%", since),
        ).fetchone()
        return r[0] if r else 0

    def close(self) -> None:
        if self._conn:
            self._conn.close()


class LongTermStore:
    def __init__(self, db_path: Path):
        self._conn: Optional[sqlite3.Connection] = None
        self.db_path = db_path

    def open(self) -> None:
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_LONGTERM_SQL)
        self._conn.commit()

    def get_preference(self, key: str) -> Optional[Any]:
        r = self._conn.execute("SELECT value FROM preferences WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else None

    def set_preference(
        self, key: str, value: Any, confidence: float = 0.8, source: str = "user"
    ) -> None:
        pid = hashlib.sha256(key.encode()).hexdigest()[:16]
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        existing = self._conn.execute(
            "SELECT value, confidence, history FROM preferences WHERE key=?", (key,)
        ).fetchone()
        history = []
        if existing:
            if confidence < existing["confidence"] - 0.1:
                return
            history = json.loads(existing["history"] or "[]")
            history.append(
                {
                    "value": existing["value"],
                    "confidence": existing["confidence"],
                    "replaced_at": now,
                }
            )
            history = history[-10:]
        self._conn.execute(
            "INSERT OR REPLACE INTO preferences(id,key,value,confidence,source,updated_at,history)"
            " VALUES(?,?,?,?,?,?,?)",
            (pid, key, json.dumps(value), confidence, source, now, json.dumps(history)),
        )
        self._conn.commit()

    def get_all_preferences(self) -> dict:
        rows = self._conn.execute("SELECT key, value FROM preferences").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    def close(self) -> None:
        if self._conn:
            self._conn.close()


class EmbeddingEngine:
    """
    Gera embeddings locais via sentence-transformers.
    Fallback: TF-IDF simples se sentence-transformers não disponível.
    """

    def __init__(self, model_name: str = "all-MiniLM-L6-v2"):
        self._model_name = model_name
        self._model = None
        self._available = False

    def initialize(self) -> None:
        try:
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self._model_name)
            self._available = True
            logger.info(f"Embeddings: sentence-transformers/{self._model_name}")
        except ImportError:
            logger.warning(
                "sentence-transformers não instalado. "
                "pip install sentence-transformers  (melhora busca semântica)"
            )
        except Exception as e:
            logger.warning(f"Embedding model error: {e}")

    def embed(self, text: str) -> Optional[list[float]]:
        if not self._available or not self._model:
            return None
        try:
            vec = self._model.encode([text[:512]], convert_to_numpy=True)[0]
            return vec.tolist()
        except Exception as e:
            logger.debug(f"Embed error: {e}")
            return None

    @property
    def available(self) -> bool:
        return self._available


class VectorStore:
    def __init__(self, path: Path, collection: str = "orion_semantic"):
        self._path = path
        self._collection_name = collection
        self._client = None
        self._collection = None
        self._available = False

    def initialize(self) -> None:
        try:
            import chromadb

            self._client = chromadb.PersistentClient(path=str(self._path))
            self._collection = self._client.get_or_create_collection(
                name=self._collection_name,
                metadata={"hnsw:space": "cosine"},
            )
            self._available = True
            logger.info(f"ChromaDB: {self._collection.count()} entradas")
        except ImportError:
            logger.warning("ChromaDB não instalado. pip install chromadb")
        except Exception as e:
            logger.warning(f"ChromaDB: {e}")

    def upsert(self, doc_id: str, content: str, metadata: dict) -> None:
        if not self._available:
            return
        try:
            self._collection.upsert(
                ids=[doc_id],
                documents=[content],
                metadatas=[{k: str(v)[:200] for k, v in metadata.items()}],
            )
        except Exception as e:
            logger.debug(f"Vector upsert: {e}")

    def search(self, query: str, k: int = 5) -> list[dict]:
        if not self._available:
            return []
        try:
            n = min(k, max(self._collection.count(), 1))
            res = self._collection.query(query_texts=[query], n_results=n)
            results = []
            for doc_id, doc, dist in zip(res["ids"][0], res["documents"][0], res["distances"][0]):
                results.append(
                    {
                        "id": doc_id,
                        "content": doc,
                        "importance": max(0.1, 1.0 - dist),
                        "type": "semantic",
                    }
                )
            return results
        except Exception as e:
            logger.debug(f"Vector search: {e}")
            return []

    @property
    def available(self) -> bool:
        return self._available


class MemoryManager:
    """
    Interface unificada de memória.
    API pública preservada da v1.
    Novo na v2:
      - Embeddings locais (sentence-transformers)
      - ChromaDB como vector store principal
      - Hybrid retrieval com salience re-ranking
      - Compression automática
      - Contradiction resolution
    """

    def __init__(self, settings: OrionSettings, security=None):
        self.settings = settings
        self._short = ShortTermMemory(settings.memory.short_term_ttl_seconds)
        self._episodic = EpisodicStore(settings.memory.db_path)
        self._long = LongTermStore(settings.memory.db_path)
        self._vectors = VectorStore(settings.memory.vector_db_path)
        self._embed = EmbeddingEngine(settings.memory.semantic_embedding_model)
        self._consolidation_task: Optional[asyncio.Task] = None
        self._ranking = settings.memory_ranking

    async def initialize(self) -> None:
        self._episodic.open()
        self._long.open()
        self._vectors.initialize()
        self._embed.initialize()
        if self.settings.memory.enable_auto_consolidation:
            self._consolidation_task = asyncio.create_task(
                self._consolidation_loop(), name="memory.consolidation"
            )
        logger.info(
            f"Memory ready | "
            f"vectors={'chromadb' if self._vectors.available else 'fts5'} | "
            f"embeddings={'on' if self._embed.available else 'off'}"
        )

    def remember(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        self._short.set(key, value, ttl)

    def recall(self, key: str) -> Optional[Any]:
        return self._short.get(key)

    async def store_episodic(
        self,
        event: str,
        content: str,
        session_id: Optional[str] = None,
        tags: Optional[list] = None,
        importance: float = 0.5,
        success_correlation: float = 0.0,
        emotional_valence: float = 0.0,
    ) -> str:
        eid = hashlib.sha256(f"{event}:{content[:80]}:{time.time()}".encode()).hexdigest()[:16]
        self._episodic.store(
            eid,
            event,
            content,
            session_id,
            tags,
            importance,
            success_correlation,
            emotional_valence,
        )
        if self._ranking.compression_enabled:
            count = self._episodic.count_similar(content[:60])
            if count >= self._ranking.compression_threshold:
                asyncio.create_task(self._compress(event, content, count))
        return eid

    async def store_semantic(
        self, content: str, tags: Optional[list] = None, session_id: Optional[str] = None
    ) -> None:
        doc_id = hashlib.sha256(content.encode()).hexdigest()[:16]
        if self._vectors.available:
            self._vectors.upsert(
                doc_id,
                content,
                {
                    "tags": json.dumps(tags or []),
                    "session_id": session_id or "",
                    "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                },
            )
        else:
            await self.store_episodic(
                "semantic", content, session_id, (tags or []) + ["semantic"], importance=0.8
            )

    async def search_relevant(self, query: str, k: int = 6) -> list[dict]:
        """
        Recuperação híbrida:
          1. Vector similarity (ChromaDB, se disponível)
          2. FTS5 full-text search
          3. Recência (últimas 48h)
        Re-ranking por salience_score.
        """
        results: list[dict] = []
        seen: set[str] = set()

        for r in self._vectors.search(query, k=k):
            if r["id"] not in seen:
                seen.add(r["id"])
                results.append(r)

        for r in self._episodic.search_fts(query, limit=k * 2):
            if r["id"] not in seen:
                seen.add(r["id"])
                results.append(r)

        for r in self._episodic.search_recent(limit=5, hours=24):
            if r["id"] not in seen:
                seen.add(r["id"])
                results.append(r)

        def _score(r: dict) -> float:
            return salience_score(
                importance=r.get("importance", 0.5),
                access_count=r.get("access_count", 0),
                last_accessed_iso=r.get("last_accessed") or r.get("created_at", ""),
                created_at_iso=r.get("created_at", ""),
                success_correlation=r.get("success_correlation", 0.0),
                emotional_valence=r.get("emotional_valence", 0.0),
            )

        results.sort(key=_score, reverse=True)

        for r in results[:k]:
            if eid := r.get("id"):
                self._episodic.touch(eid)

        return results[:k]

    def get_preference(self, key: str, default: Any = None) -> Any:
        return self._long.get_preference(key) or default

    def set_preference(
        self, key: str, value: Any, confidence: float = 0.8, source: str = "user"
    ) -> None:
        self._long.set_preference(key, value, confidence, source)
        logger.debug(f"Pref: {key}={value} ({confidence:.0%})")

    async def consolidate(self, ctx) -> None:
        intent = getattr(ctx, "interpreted_intent", {}) or {}
        summary = (
            intent.get("summary", "") if isinstance(intent, dict) else str(ctx.raw_input)[:200]
        )
        results = getattr(ctx, "execution_results", [])
        sr = sum(1 for r in results if r.get("success")) / max(len(results), 1)
        await self.store_episodic(
            event="cognitive_cycle",
            content=summary,
            session_id=getattr(ctx, "session_id", None),
            tags=["cycle"],
            importance=0.7 if getattr(ctx, "completed", False) else 0.3,
            success_correlation=sr - 0.5,
        )

    async def _compress(self, event: str, content: str, count: int) -> None:
        key = f"pattern_{event}"
        if not self.get_preference(key):
            self.set_preference(
                key,
                {"pattern": content[:120], "frequency": count, "event": event},
                confidence=min(0.9, 0.5 + count * 0.05),
                source="compression",
            )
            logger.info(f"Comprimido {count} episódios → preferência: {key}")

    async def _consolidation_loop(self) -> None:
        interval = self.settings.memory.consolidation_interval_minutes * 60
        while True:
            await asyncio.sleep(interval)
            try:
                evicted = self._short.evict_expired()
                if evicted:
                    logger.debug(f"Evicted {evicted} short-term entries")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Consolidation: {e}")

    async def shutdown(self) -> None:
        if self._consolidation_task:
            self._consolidation_task.cancel()
        self._episodic.close()
        self._long.close()
        logger.info("Memory shutdown")

    @property
    def stats(self) -> dict:
        return {
            "short_term_entries": len(self._short._store),
            "vector_store": "chromadb" if self._vectors.available else "fts5",
            "embeddings": self._embed.available,
        }
