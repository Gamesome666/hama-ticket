"""值班管理：决定一键采纳后具体派给谁。"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.core.deps import get_current_user, ops_admin, paginate
from backend.app.services import ticket_service as svc
from common.db import get_db
from common.models import DutyRoster, RoleRouting, User
from common.ontology import ROLE_LABELS

router = APIRouter(prefix="/api/duty", tags=["duty"])


class RosterIn:
    def __init__(self) -> None:  # pragma: no cover - 仅占位，实际用 pydantic 模型
        pass


from pydantic import BaseModel  # noqa: E402


class RosterCreate(BaseModel):
    duty_date: date
    team: str
    user_id: int
    shift: str = "day"
    status: str = "on_duty"
    note: str = ""


class RosterPatch(BaseModel):
    user_id: Optional[int] = None
    shift: Optional[str] = None
    status: Optional[str] = None
    note: Optional[str] = None


def _row_out(row: DutyRoster) -> dict:
    user = row.user
    role = ""
    rule = None
    return {
        "id": row.id,
        "duty_date": row.duty_date.isoformat(),
        "team": row.team,
        "shift": row.shift,
        "status": row.status,
        "note": row.note,
        "user_id": row.user_id,
        "display_name": user.display_name if user else "",
        "role": user.role if user else "",
        "role_label": ROLE_LABELS.get(user.role, "") if user else "",
    }


@router.get("/roster")
def list_roster(
    start: Optional[date] = None,
    end: Optional[date] = None,
    team: Optional[str] = None,
    role: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=400),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    start = start or date.today()
    end = end or start + timedelta(days=6)
    stmt = select(DutyRoster).where(DutyRoster.duty_date >= start, DutyRoster.duty_date <= end)
    if team:
        stmt = stmt.where(DutyRoster.team == team)
    if role:
        teams = [
            r.target_team
            for r in db.execute(select(RoleRouting).where(RoleRouting.target_role == role)).scalars().all()
        ]
        if teams:
            stmt = stmt.where(DutyRoster.team.in_(sorted(set(teams))))
    rows = (
        db.execute(stmt.order_by(DutyRoster.duty_date, DutyRoster.team).offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )
    return paginate([_row_out(r) for r in rows], len(rows), page, page_size)


@router.get("/today")
def today_duty(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list:
    rows = (
        db.execute(select(DutyRoster).where(DutyRoster.duty_date == date.today()).order_by(DutyRoster.team))
        .scalars()
        .all()
    )
    return [_row_out(r) for r in rows]


@router.get("/oncall")
def oncall(
    team: Optional[str] = None,
    business_line: Optional[str] = None,
    problem_type: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if not team:
        rule = svc.match_routing(db, business_line or "", problem_type or "")
        if rule is None:
            raise HTTPException(status_code=404, detail="没有匹配的派单规则")
        team = rule.target_team
    person = svc.duty_user_for(db, team)
    return {
        "team": team,
        "on_duty": bool(person),
        "user_id": person.id if person else None,
        "display_name": person.display_name if person else "",
        "role": person.role if person else "",
        "role_label": ROLE_LABELS.get(person.role, "") if person else "",
    }


@router.post("/roster")
def create_roster(
    body: RosterCreate,
    admin: User = Depends(ops_admin),
    db: Session = Depends(get_db),
) -> dict:
    if db.get(User, body.user_id) is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    exists = db.execute(
        select(DutyRoster).where(
            DutyRoster.duty_date == body.duty_date,
            DutyRoster.team == body.team,
            DutyRoster.shift == body.shift,
        )
    ).scalar_one_or_none()
    if exists:
        raise HTTPException(status_code=400, detail="该团队当天该班次已有值班记录")
    row = DutyRoster(**body.model_dump())
    db.add(row)
    db.commit()
    db.refresh(row)
    return _row_out(row)


@router.patch("/roster/{row_id}")
def patch_roster(
    row_id: int,
    body: RosterPatch,
    admin: User = Depends(ops_admin),
    db: Session = Depends(get_db),
) -> dict:
    row = db.get(DutyRoster, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="值班记录不存在")
    for key, value in body.model_dump(exclude_none=True).items():
        setattr(row, key, value)
    db.commit()
    db.refresh(row)
    return _row_out(row)


@router.delete("/roster/{row_id}")
def delete_roster(
    row_id: int,
    admin: User = Depends(ops_admin),
    db: Session = Depends(get_db),
) -> dict:
    row = db.get(DutyRoster, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="值班记录不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}
