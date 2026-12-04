"""派单规则：AI 分类 → 角色/团队 的映射（可运营配置）。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.core.deps import get_current_user, ops_admin
from backend.app.services import ticket_service as svc
from common.db import get_db
from common.models import RoleRouting, User
from common.ontology import ROLE_LABELS, name_of

router = APIRouter(prefix="/api/routing", tags=["routing"])


class RuleIn(BaseModel):
    business_line: str = "*"
    problem_type: str = "*"
    target_role: str
    target_team: str
    priority: int = 100
    enabled: bool = True


class RulePatch(BaseModel):
    target_role: Optional[str] = None
    target_team: Optional[str] = None
    priority: Optional[int] = None
    enabled: Optional[bool] = None


class SimulateIn(BaseModel):
    business_line: Optional[str] = ""
    problem_type: Optional[str] = ""
    needs_human: bool = False
    persist: bool = False


def _out(rule: RoleRouting) -> dict:
    return {
        "id": rule.id,
        "business_line": rule.business_line,
        "business_line_label": name_of(rule.business_line) or ("全部业务线" if rule.business_line == "*" else rule.business_line),
        "problem_type": rule.problem_type,
        "problem_type_label": name_of(rule.problem_type) or ("全部问题" if rule.problem_type == "*" else rule.problem_type),
        "target_role": rule.target_role,
        "target_role_label": ROLE_LABELS.get(rule.target_role, rule.target_role),
        "target_team": rule.target_team,
        "priority": rule.priority,
        "enabled": rule.enabled,
    }


@router.get("/rules")
def list_rules(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list:
    rules = db.execute(select(RoleRouting).order_by(RoleRouting.priority, RoleRouting.id)).scalars().all()
    return [_out(r) for r in rules]


@router.post("/rules")
def create_rule(body: RuleIn, admin: User = Depends(ops_admin), db: Session = Depends(get_db)) -> dict:
    if body.target_role not in ROLE_LABELS:
        raise HTTPException(status_code=400, detail=f"非法角色：{body.target_role}")
    exists = db.execute(
        select(RoleRouting).where(
            RoleRouting.business_line == body.business_line, RoleRouting.problem_type == body.problem_type
        )
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(status_code=400, detail="该 (业务线,问题类别) 组合已有规则")
    rule = RoleRouting(**body.model_dump())
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return _out(rule)


@router.patch("/rules/{rule_id}")
def patch_rule(
    rule_id: int, body: RulePatch, admin: User = Depends(ops_admin), db: Session = Depends(get_db)
) -> dict:
    rule = db.get(RoleRouting, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    for key, value in body.model_dump(exclude_none=True).items():
        setattr(rule, key, value)
    db.commit()
    db.refresh(rule)
    return _out(rule)


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: int, admin: User = Depends(ops_admin), db: Session = Depends(get_db)) -> dict:
    rule = db.get(RoleRouting, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="规则不存在")
    db.delete(rule)
    db.commit()
    return {"ok": True}


@router.post("/simulate")
def simulate(body: SimulateIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    result = svc.simulate_routing(db, body.business_line or "", body.problem_type or "", body.needs_human)
    result["input"] = body.model_dump()
    result["business_line_label"] = name_of(body.business_line or "") or body.business_line
    result["problem_type_label"] = name_of(body.problem_type or "") or body.problem_type
    return result
