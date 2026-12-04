"""向量检索：Milvus 可选，缺省用进程内矩阵（确定性 hash embedding）。

文章要求「Embedding 语义召回 → Rerank 精排」，这里只负责召回那一层；
精排与三路加权在 `retrieval.py`。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from common.config import settings
from common.db import get_session_factory
from common.llm import get_llm
from common.models import KnowledgeChunk, KnowledgeDoc

log = logging.getLogger("hm.vector")


@dataclass
class VectorEntry:
    chunk_id: int
    doc_id: int
    doc_type: str
    business_line: str = ""
    problem_type: str = ""
    title: str = ""
    text: str = ""
    quality: float = 1.0
    tags: List[str] = field(default_factory=list)
    source_ticket_no: str = ""
    app_version: str = ""
    device_model: str = ""
    vector: Optional[np.ndarray] = None


def _row_to_entry(chunk: KnowledgeChunk, doc: KnowledgeDoc) -> VectorEntry:
    return VectorEntry(
        chunk_id=chunk.id,
        doc_id=doc.id,
        doc_type=doc.doc_type,
        business_line=doc.business_line,
        problem_type=doc.problem_type,
        title=doc.title,
        text=chunk.text,
        quality=float(doc.quality or 1.0),
        tags=list(doc.tags or []),
        source_ticket_no=doc.source_ticket_no,
        app_version=doc.app_version,
        device_model=doc.device_model,
    )


class VectorStore:
    """文档切片向量库（内存实现，可按 MILVUS_URI 切换到 Milvus）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: List[VectorEntry] = []
        self._matrix: Optional[np.ndarray] = None
        self._signature: Optional[tuple] = None
        self.backend = "memory"
        self._milvus = None

    # ------------------------------------------------------------------ #
    def _db_signature(self, db: Session) -> tuple:
        count, max_id = db.execute(
            select(func.count(KnowledgeChunk.id), func.max(KnowledgeChunk.id))
        ).one()
        return (int(count or 0), int(max_id or 0))

    def _build(self, db: Session) -> None:
        rows = db.execute(
            select(KnowledgeChunk, KnowledgeDoc).join(KnowledgeDoc, KnowledgeChunk.doc_id == KnowledgeDoc.id)
        ).all()
        entries: List[VectorEntry] = []
        texts: List[str] = []
        for chunk, doc in rows:
            entry = _row_to_entry(chunk, doc)
            entries.append(entry)
            texts.append(f"{doc.title} {chunk.text}")
        vectors = get_llm().embed(texts) if texts else []
        matrix = np.zeros((len(entries), settings.embedding_dim), dtype=np.float32)
        for i, vec in enumerate(vectors):
            matrix[i] = np.asarray(vec, dtype=np.float32)
        # 归一化，余弦=点积
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        matrix = np.divide(matrix, np.maximum(norms, 1e-8))
        with self._lock:
            self._entries = entries
            self._matrix = matrix
        log.info("向量库就绪：%d 个切片（backend=%s）", len(entries), self.backend)

    def ensure(self, db: Optional[Session] = None, force: bool = False) -> None:
        own = db is None
        session = db or get_session_factory()()
        try:
            sig = self._db_signature(session)
            if force or sig != self._signature:
                self._build(session)
                self._signature = sig
        finally:
            if own:
                session.close()

    # ------------------------------------------------------------------ #
    def search(
        self,
        query: str,
        top_k: int = 10,
        doc_types: Optional[Iterable[str]] = None,
        business_line: str = "",
        db: Optional[Session] = None,
    ) -> List[tuple[VectorEntry, float]]:
        if not query.strip():
            return []
        self.ensure(db)
        with self._lock:
            entries, matrix = list(self._entries), self._matrix
        if not entries or matrix is None or matrix.size == 0:
            return []
        allowed = set(doc_types) if doc_types else None
        qvec = np.asarray(get_llm().embed([query])[0], dtype=np.float32)
        qn = float(np.linalg.norm(qvec)) or 1e-8
        scores = matrix @ (qvec / qn)
        idx = np.argsort(-scores)
        out: List[tuple[VectorEntry, float]] = []
        for i in idx:
            entry = entries[int(i)]
            if allowed is not None and entry.doc_type not in allowed:
                continue
            score = float(scores[int(i)])
            if business_line and entry.business_line == business_line:
                score += 0.05  # 同业务线轻微加权
            out.append((entry, round(min(max(score, 0.0), 1.0), 4)))
            if len(out) >= top_k:
                break
        return out

    # ------------------------------------------------------------------ #
    def add_document(self, db: Session, doc: KnowledgeDoc, chunks: Sequence[KnowledgeChunk]) -> int:
        """新增语料后立即生效（知识库页/经验沉淀写入时调用）。"""
        db.flush()
        self._signature = None
        self.ensure(db, force=True)
        return len(chunks)

    def stats(self) -> dict:
        with self._lock:
            total = len(self._entries)
            by_type: dict[str, int] = {}
            for entry in self._entries:
                by_type[entry.doc_type] = by_type.get(entry.doc_type, 0) + 1
        return {
            "backend": self.backend,
            "chunks": total,
            "by_type": by_type,
            "dim": settings.embedding_dim,
        }


class MilvusVectorStore(VectorStore):
    """真 Milvus 后端：向量存 Milvus，元数据仍以关系库为唯一真相。

    设计取舍（写下来免得后人改错方向）：
      * Milvus 只存 `id + vector`，元数据（标题/正文/类型/质量分）一律回查关系库
        —— 一份真相，避免「改了 MySQL 忘了改 Milvus」的经典事故；
      * 语料规模是十到百级，`ensure()` 按 (count, max_id) 签名变化时**全量重建**集合，
        确定性优先于增量复杂度；真要上百万切片再换 upsert + 差集同步；
      * 连不上/装不上 pymilvus 时自动降级回内存矩阵，绝不因为向量库把链路拖死。
    """

    COLLECTION = "hm_knowledge_chunks"

    def __init__(self) -> None:
        super().__init__()
        self.backend = "milvus"
        self._client = None
        self._stats_cache: Optional[tuple] = None
        self._connect()

    # ------------------------------------------------------------------ #
    def _connect(self) -> None:
        try:
            from pymilvus import MilvusClient

            self._client = MilvusClient(uri=settings.milvus_uri, timeout=10)
            self._ensure_collection()
            log.info("Milvus 就绪：%s / %s", settings.milvus_uri, self.COLLECTION)
        except Exception as exc:  # noqa: BLE001 - 任何失败都降级
            log.warning("Milvus 不可用（%s: %s）→ 回退内存向量库", type(exc).__name__, exc)
            self._client = None
            self.backend = "memory"

    def _ensure_collection(self) -> None:
        assert self._client is not None
        if self._client.has_collection(self.COLLECTION):
            return
        self._client.create_collection(
            collection_name=self.COLLECTION,
            dimension=settings.embedding_dim,
            metric_type="COSINE",
            primary_field_name="id",
            id_type="int",
            vector_field_name="vector",
            consistency_level="Strong",
        )

    # ------------------------------------------------------------------ #
    def _build(self, db: Session) -> None:
        if self._client is None:
            super()._build(db)
            return
        rows = db.execute(
            select(KnowledgeChunk, KnowledgeDoc).join(KnowledgeDoc, KnowledgeChunk.doc_id == KnowledgeDoc.id)
        ).all()
        entries = [_row_to_entry(chunk, doc) for chunk, doc in rows]
        texts = [f"{e.title} {e.text}" for e in entries]
        vectors = get_llm().embed(texts) if texts else []

        self._client.drop_collection(self.COLLECTION)
        self._ensure_collection()
        batch = [
            {"id": int(entry.chunk_id), "vector": [float(x) for x in vec]}
            for entry, vec in zip(entries, vectors)
            if vec is not None
        ]
        if batch:
            self._client.insert(self.COLLECTION, batch)
        self._client.flush(self.COLLECTION)
        with self._lock:
            self._entries = entries
        self._stats_cache = None  # 规模变了，下次 stats 重新数
        log.info("Milvus 已重建：%d 条切片（dim=%d）", len(batch), settings.embedding_dim)

    # ------------------------------------------------------------------ #
    def search(
        self,
        query: str,
        top_k: int = 10,
        doc_types: Optional[Iterable[str]] = None,
        business_line: str = "",
        db: Optional[Session] = None,
    ) -> List[tuple[VectorEntry, float]]:
        if self._client is None:
            return super().search(query, top_k, doc_types, business_line, db)
        if not query.strip():
            return []
        self.ensure(db)
        with self._lock:
            entries = list(self._entries)
        if not entries:
            return []
        allowed = set(doc_types) if doc_types else None
        qvec = np.asarray(get_llm().embed([query])[0], dtype=np.float32)
        try:
            hits = self._client.search(
                self.COLLECTION,
                data=[qvec.tolist()],
                limit=max(top_k * 3, top_k),
                output_fields=["id"],
            )
        except Exception as exc:  # noqa: BLE001 - 检索失败不该炸整条链路
            log.warning("Milvus 检索失败（%s），本单回退内存检索", exc)
            self._client = None
            self.backend = "memory"
            return super().search(query, top_k, doc_types, business_line, db)
        by_id = {e.chunk_id: e for e in entries}
        out: List[tuple[VectorEntry, float]] = []
        for hit in (hits[0] if hits else []):
            entry = by_id.get(int(hit["id"]))
            if entry is None:
                continue
            if allowed is not None and entry.doc_type not in allowed:
                continue
            score = float(hit["distance"])
            if business_line and entry.business_line == business_line:
                score += 0.05
            out.append((entry, round(min(max(score, 0.0), 1.0), 4)))
            if len(out) >= top_k:
                break
        return out

    # ------------------------------------------------------------------ #
    def stats(self, max_age: float = 5.0) -> dict:
        """`max_age` 秒内复用行数：Milvus 的 `count(*)` 在 Strong 一致性下约 400ms，
        而 `/api/agent/status` 会被大屏轮询 —— 每次都真查会让后台每次 status 都掉进 3s 超时。"""
        base = super().stats()
        cached = self._stats_cache
        if cached is not None and max_age > 0 and (time.time() - cached[0]) < max_age:
            rows = cached[1]
        else:
            rows = 0
            if self._client is not None:
                try:
                    rows = int(self._client.query(self.COLLECTION, output_fields=["count(*)"])[0]["count(*)"])
                except Exception:  # noqa: BLE001
                    rows = -1
            self._stats_cache = (time.time(), rows)
        base.update(
            {
                "backend": self.backend,
                # 本进程还没检索过时 `_entries` 是空的（惰性重建），
                # 此时用 Milvus 实数报 chunks，否则知识库页会显示 0 条（看着像丢了数据）。
                "chunks": len(self._entries) or (rows if rows > 0 else 0),
                "local_entries": len(self._entries),
                "milvus_rows": rows,
                "collection": self.COLLECTION,
                "metric": "COSINE",
            }
        )
        return base

_store: Optional[VectorStore] = None


def get_vector_store() -> VectorStore:
    global _store
    if _store is None:
        _store = MilvusVectorStore() if settings.milvus_uri else VectorStore()
    return _store
