"""技能（Skill）管理：渐进加载的可热更新经验，发布即对下一单生效。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from agent_service.app.skills import get_skill_registry
from backend.app.core.deps import Pagination, get_current_user, ops_admin, paginate
from common.db import get_db
from common.models import SKILL_STAGES, OperationLog, Skill, SkillVersion, User

router = APIRouter(prefix="/api/skills", tags=["skills"])
registry = get_skill_registry()

STAGE_LABELS = {
    "extract": "内容提取",
    "recommend": "方案推荐",
    "talktrack": "分类话术",
    "routing": "派单路由",
    "closure": "经验沉淀",
}

STATUS_LABELS = {"published": "已发布", "draft": "草稿", "archived": "已下线"}


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _skill_out(s: Skill, with_body: bool = False) -> Dict[str, Any]:
    data = {
        "id": s.id,
        "slug": s.slug,
        "name": s.name,
        "description": s.description or "",
        "stage": s.stage,
        "stage_label": STAGE_LABELS.get(s.stage, s.stage),
        "version": s.version,
        "status": s.status,
        "status_label": STATUS_LABELS.get(s.status, s.status),
        "published_at": _iso(s.published_at),
        "updated_by": s.updated_by,
        "updated_at": _iso(s.updated_at),
        "created_at": _iso(s.created_at),
    }
    if with_body:
        data["body_md"] = s.body_md or ""
    return data


def _version_out(v: SkillVersion) -> Dict[str, Any]:
    return {
        "id": v.id,
        "version": v.version,
        "description": v.description or "",
        "changelog": v.changelog or "",
        "created_by": v.created_by,
        "created_at": _iso(v.created_at),
        "body_md": v.body_md,
    }


def _get(db: Session, slug: str) -> Skill:
    skill = db.execute(select(Skill).where(Skill.slug == slug)).scalar_one_or_none()
    if skill is None:
        raise HTTPException(404, "技能不存在")
    return skill


@router.get("")
def list_skills(
    stage: str = "",
    status: str = "",
    keyword: str = "",
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    stmt = select(Skill)
    if stage:
        stmt = stmt.where(Skill.stage == stage)
    if status:
        stmt = stmt.where(Skill.status == status)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where((Skill.name.like(like)) | (Skill.slug.like(like)))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = db.execute(stmt.order_by(Skill.stage, Skill.id).offset(pg.offset).limit(pg.limit)).scalars().all()
    by_stage = dict(db.execute(select(Skill.stage, func.count(Skill.id)).group_by(Skill.stage)).all())
    return {
        **paginate([_skill_out(s) for s in rows], total, pg.page, pg.page_size),
        "stages": [
            {"code": code, "label": STAGE_LABELS.get(code, code), "count": int(by_stage.get(code, 0))}
            for code in SKILL_STAGES
        ],
    }


@router.get("/stages")
def list_stages(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    counts = dict(db.execute(select(Skill.stage, func.count(Skill.id)).group_by(Skill.stage)).all())
    return {
        "ok": True,
        "items": [
            {
                "code": code,
                "label": STAGE_LABELS.get(code, code),
                "count": int(counts.get(code, 0)),
                "mounted_on": STAGE_LABELS.get(code, code),
            }
            for code in SKILL_STAGES
        ],
    }


class SkillIn(BaseModel):
    slug: str = Field(..., min_length=2, max_length=96)
    name: str
    description: str = ""
    stage: str
    body_md: str = ""
    publish: bool = False


class SkillPatch(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    stage: Optional[str] = None
    body_md: Optional[str] = None


class PublishIn(BaseModel):
    changelog: str = ""


class RollbackIn(BaseModel):
    version: int
    changelog: str = ""


@router.get("/{slug}")
def get_skill(
    slug: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    skill = _get(db, slug)
    versions = (
        db.execute(
            select(SkillVersion)
            .where(SkillVersion.skill_id == skill.id)
            .order_by(SkillVersion.version.desc())
        )
        .scalars()
        .all()
    )
    return {
        "ok": True,
        "skill": _skill_out(skill, with_body=True),
        "versions": [_version_out(v) for v in versions],
    }


@router.post("")
def create_skill(
    body: SkillIn,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    if body.stage not in SKILL_STAGES:
        raise HTTPException(400, "挂载环节不合法")
    if db.execute(select(Skill).where(Skill.slug == body.slug)).scalar_one_or_none() is not None:
        raise HTTPException(400, "slug 已存在")
    skill = Skill(
        slug=body.slug,
        name=body.name,
        description=body.description,
        stage=body.stage,
        body_md=body.body_md,
        version=1,
        status="published" if body.publish else "draft",
        published_at=datetime.utcnow() if body.publish else None,
        updated_by=user.id,
    )
    db.add(skill)
    db.flush()
    db.add(
        SkillVersion(
            skill_id=skill.id,
            version=1,
            body_md=body.body_md,
            description=body.description,
            changelog="初始版本",
            created_by=user.id,
        )
    )
    db.add(
        OperationLog(
            ticket_no="",
            actor_id=user.id,
            actor_name=user.display_name or user.username,
            action="skill_create",
            detail=f"新建技能 {body.slug}（{STAGE_LABELS.get(body.stage, body.stage)}）",
            meta={"slug": body.slug, "stage": body.stage, "published": body.publish},
        )
    )
    db.commit()
    registry.invalidate()
    return {"ok": True, "skill": _skill_out(skill, with_body=True)}


@router.patch("/{slug}")
def update_skill(
    slug: str,
    body: SkillPatch,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    skill = _get(db, slug)
    if body.stage is not None:
        if body.stage not in SKILL_STAGES:
            raise HTTPException(400, "挂载环节不合法")
        skill.stage = body.stage
    if body.name is not None:
        skill.name = body.name
    if body.description is not None:
        skill.description = body.description
    if body.body_md is not None:
        skill.body_md = body.body_md
        skill.status = "draft"
    skill.updated_by = user.id
    db.add(
        OperationLog(
            ticket_no="",
            actor_id=user.id,
            actor_name=user.display_name or user.username,
            action="skill_edit",
            detail=f"编辑技能 {slug}（草稿，发布后生效）",
            meta={"slug": slug, "stage": skill.stage},
        )
    )
    db.commit()
    registry.invalidate()
    return {"ok": True, "skill": _skill_out(skill, with_body=True)}


@router.post("/{slug}/publish")
def publish_skill(
    slug: str,
    body: PublishIn,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    skill = _get(db, slug)
    skill.version = int(skill.version or 0) + 1
    skill.status = "published"
    skill.published_at = datetime.utcnow()
    skill.updated_by = user.id
    db.add(
        SkillVersion(
            skill_id=skill.id,
            version=skill.version,
            body_md=skill.body_md or "",
            description=skill.description,
            changelog=body.changelog or f"发布 v{skill.version}",
            created_by=user.id,
        )
    )
    db.add(
        OperationLog(
            ticket_no="",
            actor_id=user.id,
            actor_name=user.display_name or user.username,
            action="skill_publish",
            detail=f"发布技能 {slug} v{skill.version}，下一单生效",
            meta={"slug": slug, "version": skill.version},
        )
    )
    db.commit()
    registry.invalidate()
    return {"ok": True, "skill": _skill_out(skill, with_body=True), "hot_reloaded": True}


@router.post("/{slug}/rollback")
def rollback_skill(
    slug: str,
    body: RollbackIn,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    skill = _get(db, slug)
    target = db.execute(
        select(SkillVersion).where(
            SkillVersion.skill_id == skill.id, SkillVersion.version == body.version
        )
    ).scalar_one_or_none()
    if target is None:
        raise HTTPException(404, "目标版本不存在")
    skill.body_md = target.body_md
    if target.description:
        skill.description = target.description
    skill.version = int(skill.version or 0) + 1
    skill.status = "published"
    skill.published_at = datetime.utcnow()
    skill.updated_by = user.id
    db.add(
        SkillVersion(
            skill_id=skill.id,
            version=skill.version,
            body_md=skill.body_md,
            description=skill.description,
            changelog=body.changelog or f"回滚自 v{body.version}",
            created_by=user.id,
        )
    )
    db.add(
        OperationLog(
            ticket_no="",
            actor_id=user.id,
            actor_name=user.display_name or user.username,
            action="skill_rollback",
            detail=f"技能 {slug} 回滚到 v{body.version}，生成 v{skill.version}",
            meta={"slug": slug, "from_version": body.version, "to_version": skill.version},
        )
    )
    db.commit()
    registry.invalidate()
    return {"ok": True, "skill": _skill_out(skill, with_body=True)}


@router.delete("/{slug}")
def archive_skill(
    slug: str,
    db: Session = Depends(get_db),
    user: User = Depends(ops_admin),
) -> Dict[str, Any]:
    skill = _get(db, slug)
    skill.status = "archived"
    skill.updated_by = user.id
    db.add(
        OperationLog(
            ticket_no="",
            actor_id=user.id,
            actor_name=user.display_name or user.username,
            action="skill_archive",
            detail=f"下线技能 {slug}",
            meta={"slug": slug},
        )
    )
    db.commit()
    registry.invalidate()
    return {"ok": True}


@router.get("/{slug}/versions")
def list_versions(
    slug: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    skill = _get(db, slug)
    versions = (
        db.execute(
            select(SkillVersion)
            .where(SkillVersion.skill_id == skill.id)
            .order_by(SkillVersion.version.desc())
        )
        .scalars()
        .all()
    )
    return {"ok": True, "items": [_version_out(v) for v in versions]}
