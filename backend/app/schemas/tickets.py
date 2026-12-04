"""工单出入参。"""
from __future__ import annotations

from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class TicketCreate(BaseModel):
    title: str = Field(min_length=2, max_length=255)
    content: str = Field(min_length=2)
    source: str = "app"
    priority: str = "normal"
    device_model: str = ""
    app_version: str = ""
    user_contact: str = ""
    reporter_name: str = ""
    business_line: str = ""
    problem_type: str = ""
    extra_info: Dict[str, Any] = Field(default_factory=dict)


class TicketPatch(BaseModel):
    status: Optional[str] = None
    priority: Optional[str] = None
    assignee_id: Optional[int] = None
    business_line: Optional[str] = None
    problem_type: Optional[str] = None
    resolution: Optional[str] = None
    # 关单时前端会带解决方案说明（等价别名，服务层两个键都认）
    resolution_note: Optional[str] = None
    extra_info: Optional[Dict[str, Any]] = None
    team: Optional[str] = None


class CommentCreate(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    internal: bool = False


class AdoptRequest(BaseModel):
    note: str = ""


class RejectRequest(BaseModel):
    reason: str = ""
