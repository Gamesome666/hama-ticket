"""知识库：业务文档 / 用户补充信息 / 历史工单经验，三路检索的语料来源。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agent_service.app.vector_store import get_vector_store
from backend.app.core.deps import Pagination, get_current_user, ops_admin, paginate
from common.db import get_db
from common.models import KNOWLEDGE_TYPES, KnowledgeChunk, KnowledgeDoc, User

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])

DOC_TYPE_LABELS = {
    "business_doc": "业务文档",
    "user_supplement": "用户补充信息",
    "history_case": "历史工单经验",
}


def split_chunks(text: str, size: int = 500, overlap: int = 50) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    out: List[str] = []
    step = max(1, size - overlap)
    for start in range(0, len(text), step):
        piece = text[start : start + size].strip()
        if piece:
            out.append(piece)
        if start + size >= len(text):
            break
    return out


def _doc_out(d: KnowledgeDoc, chunk_count: int = 0) -> Dict[str, Any]:
    return {
        "id": d.id,
        "title": d.title,
        "doc_type": d.doc_type,
        "doc_type_label": DOC_TYPE_LABELS.get(d.doc_type, d.doc_type),
        "business_line": d.business_line or "",
        "problem_type": d.problem_type or "",
        "device_model": d.device_model or "",
        "app_version": d.app_version or "",
        "source_ticket_no": d.source_ticket_no or "",
        "tags": d.tags or [],
        "status": d.status,
        "quality": d.quality,
        "chunk_count": chunk_count,
        "content_length": len(d.content or ""),
        "created_at": d.created_at.isoformat() if d.created_at else None,
        "updated_at": d.updated_at.isoformat() if d.updated_at else None,
    }


def _index(db: Session, doc: KnowledgeDoc) -> int:
    """切块并写入向量库（内存/Milvus）。返回切块数。"""
    pieces = split_chunks(doc.content, 500, 50)
    for idx, piece in enumerate(pieces):
        db.add(
            KnowledgeChunk(
                doc_id=doc.id,
                chunk_index=idx,
                text=piece,
                token_len=len(piece),
                vector_id=f"doc{doc.id}-c{idx}",
                meta={"doc_type": doc.doc_type, "business_line": doc.business_line or ""},
            )
        )
    db.flush()
    try:
        get_vector_store().ensure(db, force=True)
    except Exception:  # 索引失败不阻塞业务写入
        pass
    return len(pieces)


@router.get("/docs")
def list_docs(
    doc_type: str = "",
    business_line: str = "",
    keyword: str = "",
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    stmt = select(KnowledgeDoc)
    if doc_type:
        stmt = stmt.where(KnowledgeDoc.doc_type == doc_type)
    if business_line:
        stmt = stmt.where(KnowledgeDoc.business_line == business_line)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where((KnowledgeDoc.title.like(like)) | (KnowledgeDoc.content.like(like)))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = db.execute(stmt.order_by(KnowledgeDoc.id.desc()).offset(pg.offset).limit(pg.limit)).scalars().all()
    counts = dict(
        db.execute(select(KnowledgeChunk.doc_id, func.count(KnowledgeChunk.id)).group_by(KnowledgeChunk.doc_id)).all()
    )
    by_type = dict(
        db.execute(select(KnowledgeDoc.doc_type, func.count(KnowledgeDoc.id)).group_by(KnowledgeDoc.doc_type)).all()
    )
    return {
        **paginate([_doc_out(d, int(counts.get(d.id, 0))) for d in rows], total, pg.page, pg.page_size),
        "doc_types": [
            {"code": code, "label": DOC_TYPE_LABELS.get(code, code), "count": int(by_type.get(code, 0))}
            for code in KNOWLEDGE_TYPES
        ],
    }


class DocIn(BaseModel):
    title: str = Field(..., min_length=2, max_length=255)
    doc_type: str = "business_doc"
    business_line: str = ""
    problem_type: str = ""
    content: str = Field(..., min_length=1)
    device_model: str = ""
    app_version: str = ""
    tags: List[str] = Field(default_factory=list)
    quality: float = 0.8


@router.post("/docs")
def create_doc(
    body: DocIn,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    if body.doc_type not in KNOWLEDGE_TYPES:
        raise HTTPException(400, "知识类型不合法")
    doc = KnowledgeDoc(
        title=body.title,
        doc_type=body.doc_type,
        business_line=body.business_line or None,
        problem_type=body.problem_type or None,
        content=body.content,
        device_model=body.device_model or None,
        app_version=body.app_version or None,
        tags=body.tags,
        status="active",
        quality=body.quality,
    )
    db.add(doc)
    db.flush()
    chunks = _index(db, doc)
    db.commit()
    return {"ok": True, "doc": _doc_out(doc, chunks)}


@router.get("/docs/{doc_id}")
def get_doc(
    doc_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    doc = db.get(KnowledgeDoc, doc_id)
    if doc is None:
        raise HTTPException(404, "文档不存在")
    chunks = (
        db.execute(
            select(KnowledgeChunk).where(KnowledgeChunk.doc_id == doc_id).order_by(KnowledgeChunk.chunk_index)
        )
        .scalars()
        .all()
    )
    detail = _doc_out(doc, len(chunks))
    detail["content"] = doc.content
    return {
        "ok": True,
        "doc": detail,
        "chunks": [
            {"id": c.id, "chunk_index": c.chunk_index, "text": c.text, "token_len": c.token_len} for c in chunks
        ],
    }


@router.delete("/docs/{doc_id}")
def delete_doc(
    doc_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    doc = db.get(KnowledgeDoc, doc_id)
    if doc is None:
        raise HTTPException(404, "文档不存在")
    for chunk in db.execute(select(KnowledgeChunk).where(KnowledgeChunk.doc_id == doc_id)).scalars().all():
        db.delete(chunk)
    db.delete(doc)
    db.commit()
    try:
        get_vector_store().ensure(db, force=True)
    except Exception:
        pass
    return {"ok": True}


@router.get("/search")
def search(
    q: str = Query(..., min_length=1),
    top_k: int = Query(8, ge=1, le=50),
    doc_type: str = "",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    store = get_vector_store()
    try:
        store.ensure(db)
        hits = store.search(q, top_k=top_k, doc_types=[doc_type] if doc_type else None, db=db)
    except Exception as exc:  # 向量库不可用时退回关键词
        like = f"%{q}%"
        rows = db.execute(
            select(KnowledgeDoc).where(KnowledgeDoc.content.like(like)).limit(top_k)
        ).scalars().all()
        return {
            "ok": True,
            "query": q,
            "mode": "keyword_fallback",
            "error": str(exc)[:200],
            "items": [
                {
                    "doc_id": d.id,
                    "title": d.title,
                    "doc_type": d.doc_type,
                    "doc_type_label": DOC_TYPE_LABELS.get(d.doc_type, d.doc_type),
                    "snippet": (d.content or "")[:200],
                    "score": 0.5,
                }
                for d in rows
            ],
        }
    return {
        "ok": True,
        "query": q,
        "mode": "vector",
        "items": [
            {
                "doc_id": entry.doc_id,
                "chunk_id": entry.chunk_id,
                "title": entry.title,
                "doc_type": entry.doc_type,
                "doc_type_label": DOC_TYPE_LABELS.get(entry.doc_type, entry.doc_type),
                "business_line": entry.business_line,
                "snippet": entry.text[:240],
                "score": round(float(score), 4),
            }
            for entry, score in hits
        ],
    }


@router.get("/stats")
def stats(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    docs = db.execute(select(func.count(KnowledgeDoc.id))).scalar() or 0
    chunks = db.execute(select(func.count(KnowledgeChunk.id))).scalar() or 0
    by_type = dict(
        db.execute(select(KnowledgeDoc.doc_type, func.count(KnowledgeDoc.id)).group_by(KnowledgeDoc.doc_type)).all()
    )
    store_stats: Dict[str, Any] = {}
    try:
        store_stats = get_vector_store().stats()
    except Exception as exc:
        store_stats = {"error": str(exc)[:200]}
    return {
        "ok": True,
        "docs": int(docs),
        "chunks": int(chunks),
        "by_type": [
            {"code": code, "label": DOC_TYPE_LABELS.get(code, code), "count": int(by_type.get(code, 0))}
            for code in KNOWLEDGE_TYPES
        ],
        "vector_store": store_stats,
    }
