"""业务本体管理：图谱、实体/关系增删改、审计、跨业务线洞察。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agent_service.app.graphrag import get_graph_store
from backend.app.core.deps import Pagination, get_current_user, ops_admin, paginate
from common.db import get_db
from common.models import OntologyAudit, OntologyEntity, OntologyRelation, OntologyType, User
from common.ontology import (
    ENTITY_TYPES,
    RELATION_LABELS,
    RELATION_TYPES,
    TYPE_LABELS,
    normalize_code,
)

router = APIRouter(prefix="/api/ontology", tags=["ontology"])
store = get_graph_store()


def _type_out(t) -> Dict[str, Any]:
    return {
        "code": t.code,
        "name": t.name,
        "kind": t.kind,
        "description": t.description,
    }


def _entity_out(e: OntologyEntity) -> Dict[str, Any]:
    return {
        "id": e.id,
        "type_code": e.type_code,
        "type_label": TYPE_LABELS.get(e.type_code, e.type_code),
        "code": e.code,
        "name": e.name,
        "props": e.props or {},
        "status": e.status,
        "source": e.source,
        "mention_count": e.mention_count,
    }


def _relation_out(r: OntologyRelation, by_id: Dict[int, OntologyEntity]) -> Dict[str, Any]:
    src = by_id.get(r.from_entity_id)
    dst = by_id.get(r.to_entity_id)
    return {
        "id": r.id,
        "relation_code": r.relation_code,
        "relation_label": RELATION_LABELS.get(r.relation_code, r.relation_code),
        "from_entity_id": r.from_entity_id,
        "to_entity_id": r.to_entity_id,
        "from_code": src.code if src else "",
        "from_name": src.name if src else "",
        "to_code": dst.code if dst else "",
        "to_name": dst.name if dst else "",
        "weight": r.weight,
        "source": r.source,
    }


@router.get("/types")
def list_types(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    counts = dict(
        db.execute(select(OntologyEntity.type_code, func.count(OntologyEntity.id)).group_by(OntologyEntity.type_code)).all()
    )
    rel_counts = dict(
        db.execute(
            select(OntologyRelation.relation_code, func.count(OntologyRelation.id)).group_by(
                OntologyRelation.relation_code
            )
        ).all()
    )
    entities = []
    for t in ENTITY_TYPES:
        item = _type_out(t)
        item["count"] = int(counts.get(t.code, 0))
        entities.append(item)
    relations = []
    for t in RELATION_TYPES:
        item = _type_out(t)
        item["count"] = int(rel_counts.get(t.code, 0))
        relations.append(item)
    return {"entity_types": entities, "relation_types": relations}


@router.get("/graph")
def graph(
    focus: str = Query("", description="聚焦某个实体 code，返回多跳子图"),
    limit: int = Query(120, ge=10, le=400),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    payload = store.payload(db, focus=focus, limit=limit)
    payload["ok"] = True
    return payload


@router.get("/entities")
def list_entities(
    type_code: str = "",
    keyword: str = "",
    status: str = "",
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    stmt = select(OntologyEntity)
    if type_code:
        stmt = stmt.where(OntologyEntity.type_code == type_code)
    if status:
        stmt = stmt.where(OntologyEntity.status == status)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where((OntologyEntity.name.like(like)) | (OntologyEntity.code.like(like)))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(
            stmt.order_by(OntologyEntity.mention_count.desc(), OntologyEntity.id)
            .offset(pg.offset)
            .limit(pg.limit)
        )
        .scalars()
        .all()
    )
    return paginate([_entity_out(e) for e in rows], total, pg.page, pg.page_size)


class EntityIn(BaseModel):
    type_code: str
    code: str = ""
    name: str
    props: Dict[str, Any] = Field(default_factory=dict)
    status: str = "active"


class EntityPatch(BaseModel):
    name: Optional[str] = None
    props: Optional[Dict[str, Any]] = None
    status: Optional[str] = None


@router.post("/entities")
def create_entity(
    body: EntityIn,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    if body.type_code not in {t.code for t in ENTITY_TYPES}:
        raise HTTPException(400, "实体类型不存在")
    code = normalize_code(body.code or body.name)
    exists = db.execute(
        select(OntologyEntity).where(
            OntologyEntity.type_code == body.type_code, OntologyEntity.code == code
        )
    ).scalar_one_or_none()
    if exists is not None:
        raise HTTPException(400, "同类型下该实体已存在")
    entity = store.upsert_entity(db, body.type_code, code, body.name, body.props, source="manual")
    store.audit(
        db,
        actor_id=user.id,
        actor_name=user.display_name or user.username,
        action="create_entity",
        target_kind="entity",
        target_id=entity.id,
        summary=f"新增实体 {body.type_code}/{code}",
        after=_entity_out(entity),
    )
    db.commit()
    return {"ok": True, "entity": _entity_out(entity)}


@router.patch("/entities/{entity_id}")
def update_entity(
    entity_id: int,
    body: EntityPatch,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    entity = db.get(OntologyEntity, entity_id)
    if entity is None:
        raise HTTPException(404, "实体不存在")
    before = _entity_out(entity)
    if body.name is not None:
        entity.name = body.name
    if body.props is not None:
        entity.props = {**(entity.props or {}), **body.props}
    if body.status is not None:
        entity.status = body.status
    store.audit(
        db,
        actor_id=user.id,
        actor_name=user.display_name or user.username,
        action="update_entity",
        target_kind="entity",
        target_id=entity.id,
        summary=f"修改实体 {entity.code}",
        before=before,
        after=_entity_out(entity),
    )
    db.commit()
    return {"ok": True, "entity": _entity_out(entity)}


@router.delete("/entities/{entity_id}")
def delete_entity(
    entity_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    entity = db.get(OntologyEntity, entity_id)
    if entity is None:
        raise HTTPException(404, "实体不存在")
    if entity.source == "static":
        raise HTTPException(400, "内置本体不可删除，可改为停用")
    before = _entity_out(entity)
    for rel in db.execute(
        select(OntologyRelation).where(
            (OntologyRelation.from_entity_id == entity_id)
            | (OntologyRelation.to_entity_id == entity_id)
        )
    ).scalars().all():
        db.delete(rel)
    db.delete(entity)
    store.audit(
        db,
        actor_id=user.id,
        actor_name=user.display_name or user.username,
        action="delete_entity",
        target_kind="entity",
        target_id=entity_id,
        summary=f"删除实体 {before['code']}",
        before=before,
    )
    db.commit()
    return {"ok": True}


@router.get("/relations")
def list_relations(
    relation_code: str = "",
    code: str = "",
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    stmt = select(OntologyRelation)
    if relation_code:
        stmt = stmt.where(OntologyRelation.relation_code == relation_code)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = db.execute(stmt.order_by(OntologyRelation.id).offset(pg.offset).limit(pg.limit)).scalars().all()
    entities = db.execute(select(OntologyEntity)).scalars().all()
    by_id = {e.id: e for e in entities}
    items = [_relation_out(r, by_id) for r in rows]
    if code:
        items = [r for r in items if code in (r["from_code"], r["to_code"])]
    return paginate(items, total, pg.page, pg.page_size)


class RelationIn(BaseModel):
    relation_code: str
    from_code: str
    to_code: str
    weight: float = 1.0


@router.post("/relations")
def create_relation(
    body: RelationIn,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    if body.relation_code not in {t.code for t in RELATION_TYPES}:
        raise HTTPException(400, "关系类型不存在")
    src = db.execute(
        select(OntologyEntity).where(OntologyEntity.code == normalize_code(body.from_code))
    ).scalars().first()
    dst = db.execute(
        select(OntologyEntity).where(OntologyEntity.code == normalize_code(body.to_code))
    ).scalars().first()
    if src is None or dst is None:
        raise HTTPException(400, "起点或终点实体不存在")
    rel = store.link(db, body.relation_code, src.id, dst.id, weight=body.weight, source="manual")
    store.audit(
        db,
        actor_id=user.id,
        actor_name=user.display_name or user.username,
        action="create_relation",
        target_kind="relation",
        target_id=rel.id,
        summary=f"新增关系 {body.relation_code} {src.code}→{dst.code}",
    )
    db.commit()
    return {"ok": True, "relation": _relation_out(rel, {src.id: src, dst.id: dst})}


@router.delete("/relations/{relation_id}")
def delete_relation(
    relation_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    rel = db.get(OntologyRelation, relation_id)
    if rel is None:
        raise HTTPException(404, "关系不存在")
    store.audit(
        db,
        actor_id=user.id,
        actor_name=user.display_name or user.username,
        action="delete_relation",
        target_kind="relation",
        target_id=rel.id,
        summary=f"删除关系 {rel.relation_code}#{rel.id}",
    )
    db.delete(rel)
    db.commit()
    return {"ok": True}


@router.get("/audits")
def list_audits(
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    total = db.execute(select(func.count(OntologyAudit.id))).scalar() or 0
    rows = (
        db.execute(
            select(OntologyAudit).order_by(OntologyAudit.id.desc()).offset(pg.offset).limit(pg.limit)
        )
        .scalars()
        .all()
    )
    items = [
        {
            "id": a.id,
            "actor_id": a.actor_id,
            "actor_name": a.actor_name or "",
            "action": a.action,
            "target_kind": a.target_kind,
            "target_id": a.target_id,
            "summary": a.summary,
            "before": a.before,
            "after": a.after,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in rows
    ]
    return paginate(items, total, pg.page, pg.page_size)


@router.get("/insights")
def insights(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """跨业务线反复出现的问题 + 高频实体，给管理员看本体治理价值。"""
    cross = store.cross_line_problems(db)
    hot = db.execute(
        select(OntologyEntity)
        .where(OntologyEntity.type_code == "problem_category")
        .order_by(OntologyEntity.mention_count.desc())
        .limit(10)
    ).scalars().all()
    auto_discovered = db.execute(
        select(func.count(OntologyEntity.id)).where(OntologyEntity.source == "auto_discovered")
    ).scalar() or 0
    return {
        "ok": True,
        "cross_line_problems": cross,
        "hot_problems": [
            {"code": e.code, "name": e.name, "mention_count": e.mention_count} for e in hot
        ],
        "auto_discovered": auto_discovered,
        "backend": store.backend,
    }


@router.get("/search")
def search(
    keyword: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    rows = store.search(db, keyword, limit=limit)
    return {"ok": True, "keyword": keyword, "items": rows}
