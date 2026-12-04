"""事件契约：与数据库 binlog 格式对齐的工单变更事件。

真实企业用 Canal / Debezium 抓 binlog；本项目由业务代码自发同格式事件，
消费端（Agent 层）对此毫无感知 —— 契约一致，后续可无痛换成真实 binlog 采集。

Topic 规划（每条链路一个 Topic，Agent 之间不直接调用）：
    hm.ticket.events       工单变更事件入口
    hm.agent.classify      分流/分类 Agent
    hm.agent.extract       内容提取 Agent
    hm.agent.recommend     方案推荐 Agent（RAG 三路混合检索 + 精排）
    hm.agent.talktrack     分类话术 Agent（已关单但未真正解决）
    hm.agent.deposit       经验沉淀 Agent（已关单且已解决）
    hm.agent.result        Agent 产出汇总
    hm.agent.writeback     方案回流消费者（写回工单 AI 字段 + 幂等）
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class Topics:
    EVENTS = "hm.ticket.events"
    CLASSIFY = "hm.agent.classify"
    EXTRACT = "hm.agent.extract"
    RECOMMEND = "hm.agent.recommend"
    TALKTRACK = "hm.agent.talktrack"
    DEPOSIT = "hm.agent.deposit"
    RESULT = "hm.agent.result"
    WRITEBACK = "hm.agent.writeback"
    DLQ = "hm.agent.dlq"

    ALL = [EVENTS, CLASSIFY, EXTRACT, RECOMMEND, TALKTRACK, DEPOSIT, RESULT, WRITEBACK, DLQ]


class TicketSnapshot(BaseModel):
    """binlog 的 after/before 镜像（字段名与 tickets 表一致，便于消费端零翻译）。"""

    id: int
    ticket_no: str
    title: str = ""
    content: str = ""
    source: str = "app"
    reporter_name: str = ""
    reporter_contact: str = ""
    device_model: str = ""
    app_version: str = ""
    business_line: str = ""
    problem_type: str = ""
    status: str = "pending"
    priority: str = "normal"
    team: str = "客服中心"
    assignee_id: Optional[int] = None
    resolution_note: str = ""
    version: int = 1
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None


class BinlogMeta(BaseModel):
    """模拟 binlog 位点信息，消费端可据此做顺序/断点续传。"""

    database: str = "hm_ticket"
    table: str = "tickets"
    pos: int = 0
    server_id: int = 1
    gtid: str = ""


class TicketEvent(BaseModel):
    schema_version: int = 1
    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    event_type: str  # ticket.created / ticket.updated / ticket.closed
    occurred_at: datetime = Field(default_factory=datetime.now)
    binlog: BinlogMeta = Field(default_factory=BinlogMeta)
    before: Optional[TicketSnapshot] = None
    after: TicketSnapshot
    changed_fields: List[str] = Field(default_factory=list)
    # 幂等键 = 工单号 + 事件类型 + 工单版本号：同一条工单同一种事件只会被处理一次
    idempotency_key: str = ""
    trace_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    source: str = "ticket-service"

    def routing_chain(self) -> str:
        """确定性分流（状态机，不赌模型）：待处理走推荐链路，已关单走闭环判定链路。"""
        if self.after.status == "closed":
            return "closure"
        return "recommend"


class StageMessage(BaseModel):
    """Agent 之间传递的消息信封（Topic 载荷）。"""

    schema_version: int = 1
    trace_id: str
    run_id: int
    stage: str
    ticket_id: int
    ticket_no: str
    chain: str = "recommend"
    idempotency_key: str
    attempt: int = 0
    payload: Dict[str, Any] = Field(default_factory=dict)


def snapshot_from_orm(ticket: Any) -> TicketSnapshot:
    """ORM Ticket -> 事件镜像。"""
    return TicketSnapshot(
        id=ticket.id,
        ticket_no=ticket.ticket_no,
        title=ticket.title,
        content=ticket.content,
        source=ticket.source,
        reporter_name=ticket.reporter_name,
        reporter_contact=ticket.reporter_contact,
        device_model=ticket.device_model,
        app_version=ticket.app_version,
        business_line=ticket.business_line,
        problem_type=ticket.problem_type,
        status=ticket.status,
        priority=ticket.priority,
        team=ticket.team,
        assignee_id=ticket.assignee_id,
        resolution_note=ticket.resolution_note or "",
        version=ticket.version,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
        closed_at=ticket.closed_at,
    )


def build_event(
    event_type: str,
    before: Optional[TicketSnapshot],
    after: TicketSnapshot,
    changed_fields: Optional[List[str]] = None,
    binlog_pos: int = 0,
) -> TicketEvent:
    idem = f"{after.ticket_no}:{event_type}:{after.version}"
    return TicketEvent(
        event_type=event_type,
        before=before,
        after=after,
        changed_fields=changed_fields or [],
        idempotency_key=idem,
        binlog=BinlogMeta(pos=binlog_pos or after.version),
    )


def event_type_for(before: Optional[TicketSnapshot], after: TicketSnapshot) -> str:
    if before is None:
        return "ticket.created"
    if after.status == "closed" and (before.status != "closed"):
        return "ticket.closed"
    return "ticket.updated"
