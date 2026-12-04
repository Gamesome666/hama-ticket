"""用户管理（仅管理员可写）。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from backend.app.core.deps import Pagination, admin_only, get_current_user, paginate
from backend.app.schemas.users import (
    ResetPasswordRequest,
    UserCreate,
    UserUpdate,
    user_out,
)
from common.db import get_db
from common.models import OperationLog, User
from common.ontology import ROLE_LABELS
from common.security import hash_password

router = APIRouter(prefix="/api/users", tags=["users"])


@router.get("")
def list_users(
    keyword: Optional[str] = None,
    role: Optional[str] = None,
    page: Pagination = Depends(),
    _user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    stmt = select(User)
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(or_(User.username.like(like), User.display_name.like(like), User.team.like(like)))
    if role:
        stmt = stmt.where(User.role == role)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(stmt.order_by(User.id).offset(page.offset).limit(page.limit)).scalars().all()
    return paginate([user_out(u) for u in rows], total, page.page, page.page_size)


@router.post("")
def create_user(
    body: UserCreate,
    admin: User = Depends(admin_only),
    db: Session = Depends(get_db),
) -> dict:
    if body.role not in ROLE_LABELS:
        raise HTTPException(status_code=400, detail=f"非法角色：{body.role}")
    if db.execute(select(User).where(User.username == body.username)).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="用户名已存在")
    user = User(
        username=body.username,
        password_hash=hash_password(body.password),
        display_name=body.display_name or body.username,
        role=body.role,
        team=body.team,
        email=body.email,
    )
    db.add(user)
    db.flush()
    db.add(
        OperationLog(
            actor_id=admin.id, actor_name=admin.display_name, action="user.create",
            detail=f"新建账号 {user.username}({user.role})", meta={"user_id": user.id},
        )
    )
    db.commit()
    return user_out(user)


@router.patch("/{user_id}")
def update_user(
    user_id: int,
    body: UserUpdate,
    admin: User = Depends(admin_only),
    db: Session = Depends(get_db),
) -> dict:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    before = user_out(user)
    for field, value in body.model_dump(exclude_none=True).items():
        if field == "role" and value not in ROLE_LABELS:
            raise HTTPException(status_code=400, detail=f"非法角色：{value}")
        setattr(user, field, value)
    db.add(
        OperationLog(
            actor_id=admin.id, actor_name=admin.display_name, action="user.update",
            detail=f"修改账号 {user.username}",
            meta={"before": before, "after": user_out(user)},
        )
    )
    db.commit()
    return user_out(user)


@router.post("/{user_id}/reset-password")
def reset_password(
    user_id: int,
    body: ResetPasswordRequest,
    admin: User = Depends(admin_only),
    db: Session = Depends(get_db),
) -> dict:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    user.password_hash = hash_password(body.new_password)
    db.add(
        OperationLog(
            actor_id=admin.id, actor_name=admin.display_name, action="user.reset_password",
            detail=f"重置密码 {user.username}",
        )
    )
    db.commit()
    return {"ok": True, "detail": "密码已重置"}
