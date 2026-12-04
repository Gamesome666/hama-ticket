"""工单域数据模型（唯一事实源）。

四存储映射：
- MySQL / SQLite：本文件全部业务表（工单、用户、值班、本体账本、技能、Agent 运行记录…）
- Redis：幂等键、技能热更新缓存、队列深度计数（见 agent_service/store/idempotency.py）
- Milvus / 本地向量库：knowledge_chunks 的向量（见 agent_service/rag/vector_store.py）
- Neo4j / 本地图库：ontology_entities + ontology_relations 的图投影
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from common.db import Base


def _now() -> datetime:
    return datetime.now()


# --------------------------------------------------------------------------- #
# 账号 / 权限 / 值班
# --------------------------------------------------------------------------- #
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str] = mapped_column(String(64), default="")
    # admin / customer_service(客服) / content_ops(内容运营) / dev(产研) / ops(运维)
    role: Mapped[str] = mapped_column(String(32), index=True, default="customer_service")
    team: Mapped[str] = mapped_column(String(64), default="客服中心")
    email: Mapped[str] = mapped_column(String(128), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class DutyRoster(Base):
    """值班管理：决定「一键采纳后派给谁」。"""

    __tablename__ = "duty_roster"
    __table_args__ = (UniqueConstraint("duty_date", "team", "shift", name="uq_duty_slot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    duty_date: Mapped[date] = mapped_column(Date, index=True)
    team: Mapped[str] = mapped_column(String(64), index=True)
    shift: Mapped[str] = mapped_column(String(16), default="day")  # day / night
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(16), default="on_duty")  # on_duty / leave
    note: Mapped[str] = mapped_column(String(255), default="")

    user: Mapped[User] = relationship(lazy="joined")


class RoleRouting(Base):
    """AI 分类 → 受理角色/团队的映射表（可运营配置）。"""

    __tablename__ = "role_routing"
    __table_args__ = (
        UniqueConstraint("business_line", "problem_type", name="uq_role_routing_pair"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    business_line: Mapped[str] = mapped_column(String(64), index=True, default="*")
    problem_type: Mapped[str] = mapped_column(String(64), index=True, default="*")
    target_role: Mapped[str] = mapped_column(String(32))  # content_ops / dev / ops / customer_service
    target_team: Mapped[str] = mapped_column(String(64))
    priority: Mapped[int] = mapped_column(Integer, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


# --------------------------------------------------------------------------- #
# 工单
# --------------------------------------------------------------------------- #
TICKET_STATUSES = ("pending", "processing", "pending_confirm", "resolved", "closed")


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        Index("ix_tickets_status_created", "status", "created_at"),
        Index("ix_tickets_line_type", "business_line", "problem_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_no: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(255))
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32), default="app")  # app/phone/web/wechat
    reporter_name: Mapped[str] = mapped_column(String(64), default="")
    reporter_contact: Mapped[str] = mapped_column(String(128), default="")
    device_model: Mapped[str] = mapped_column(String(64), default="")
    app_version: Mapped[str] = mapped_column(String(32), default="")

    # 人工/客服填写的分类（AI 结果另存 ai_* 字段，采纳后才回填到这里）
    business_line: Mapped[str] = mapped_column(String(64), default="")
    problem_type: Mapped[str] = mapped_column(String(64), default="")

    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    priority: Mapped[str] = mapped_column(String(16), default="normal")  # low/normal/high/urgent
    team: Mapped[str] = mapped_column(String(64), default="客服中心")
    assignee_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    assignee_role: Mapped[str] = mapped_column(String(32), default="")
    resolution_note: Mapped[str] = mapped_column(Text, default="")
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    version: Mapped[int] = mapped_column(Integer, default=1)
    extra_info: Mapped[Any] = mapped_column(JSON, default=dict)  # 用户补充信息（三路检索的一路）
    created_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)

    # ---- AI 智能分析卡片（回流消费者唯一写入入口） ----
    ai_status: Mapped[str] = mapped_column(String(16), default="none")  # none/queued/running/done/failed
    ai_run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ai_trace_id: Mapped[str] = mapped_column(String(64), default="")
    ai_business_line: Mapped[str] = mapped_column(String(64), default="")
    ai_problem_type: Mapped[str] = mapped_column(String(64), default="")
    ai_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    ai_need_human: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_summary: Mapped[str] = mapped_column(Text, default="")
    ai_solution: Mapped[Any] = mapped_column(JSON, default=list)  # [{step, action, owner}]
    ai_evidence: Mapped[Any] = mapped_column(JSON, default=list)  # 三路检索证据（带出处）
    ai_talk_track: Mapped[str] = mapped_column(Text, default="")  # 分类话术链路产出
    ai_verdict: Mapped[str] = mapped_column(String(24), default="")  # 已关单链路：resolved/unresolved/unknown
    ai_model: Mapped[str] = mapped_column(String(64), default="")
    ai_chain: Mapped[str] = mapped_column(String(32), default="")  # recommend / closure
    ai_tokens: Mapped[int] = mapped_column(Integer, default=0)
    ai_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    ai_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # 采纳 / 驳回（DPO 偏好信号来源）
    ai_adopted: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_adopted_by: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    ai_adopted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    events: Mapped[list["TicketEvent"]] = relationship(back_populates="ticket", lazy="selectin")
    logs: Mapped[list["OperationLog"]] = relationship(back_populates="ticket", lazy="selectin")


class TicketEvent(Base):
    """事务性 Outbox：工单变更与事件在同一事务落库，提交后由 dispatcher 投递。"""

    __tablename__ = "ticket_events"
    __table_args__ = (Index("ix_ticket_events_status", "status", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    ticket_no: Mapped[str] = mapped_column(String(32), index=True)
    payload: Mapped[Any] = mapped_column(JSON)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/sent/failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    ticket: Mapped[Ticket] = relationship(back_populates="events")


class OperationLog(Base):
    __tablename__ = "operation_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_id: Mapped[Optional[int]] = mapped_column(ForeignKey("tickets.id"), nullable=True)
    ticket_no: Mapped[str] = mapped_column(String(32), default="", index=True)
    actor_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(64), default="system")
    action: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)

    ticket: Mapped[Optional[Ticket]] = relationship(back_populates="logs")


class ProcessedEvent(Base):
    """幂等账本（Redis 不可用时的兜底，同时作为审计）。"""

    __tablename__ = "processed_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    stage: Mapped[str] = mapped_column(String(48), default="")
    ticket_no: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# --------------------------------------------------------------------------- #
# 知识库（RAG 语料）
# --------------------------------------------------------------------------- #
KNOWLEDGE_TYPES = ("business_doc", "user_supplement", "history_case")


class KnowledgeDoc(Base):
    __tablename__ = "knowledge_docs"
    __table_args__ = (Index("ix_knowledge_type_line", "doc_type", "business_line"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255))
    doc_type: Mapped[str] = mapped_column(String(32), index=True)  # business_doc / user_supplement / history_case
    business_line: Mapped[str] = mapped_column(String(64), default="")
    problem_type: Mapped[str] = mapped_column(String(64), default="")
    content: Mapped[str] = mapped_column(Text)
    device_model: Mapped[str] = mapped_column(String(64), default="")
    app_version: Mapped[str] = mapped_column(String(32), default="")
    source_ticket_no: Mapped[str] = mapped_column(String(32), default="", index=True)
    tags: Mapped[Any] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active/archived
    quality: Mapped[float] = mapped_column(Float, default=1.0)  # 经验沉淀质量分（采纳率）
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (Index("ix_chunk_doc", "doc_id", "chunk_index"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    doc_id: Mapped[int] = mapped_column(ForeignKey("knowledge_docs.id"), index=True)
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    token_len: Mapped[int] = mapped_column(Integer, default=0)
    vector_id: Mapped[str] = mapped_column(String(96), default="", index=True)
    meta: Mapped[Any] = mapped_column(JSON, default=dict)


# --------------------------------------------------------------------------- #
# 业务本体（GraphRAG 账本）
# --------------------------------------------------------------------------- #
class OntologyType(Base):
    """6 类实体 + 5 类关系的静态类型清单。"""

    __tablename__ = "ontology_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16), default="entity")  # entity / relation
    description: Mapped[str] = mapped_column(Text, default="")
    is_static: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class OntologyEntity(Base):
    __tablename__ = "ontology_entities"
    __table_args__ = (
        UniqueConstraint("type_code", "code", name="uq_entity_type_code"),
        Index("ix_entity_type", "type_code"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type_code: Mapped[str] = mapped_column(String(64), index=True)
    code: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(128))
    props: Mapped[Any] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="active")
    # static(内置) / auto_discovered(处理工单时自动登记) / manual(本体管理页新增)
    source: Mapped[str] = mapped_column(String(24), default="manual")
    mention_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class OntologyRelation(Base):
    __tablename__ = "ontology_relations"
    __table_args__ = (
        UniqueConstraint(
            "relation_code", "from_entity_id", "to_entity_id", name="uq_relation_triple"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    relation_code: Mapped[str] = mapped_column(String(64), index=True)
    from_entity_id: Mapped[int] = mapped_column(ForeignKey("ontology_entities.id"), index=True)
    to_entity_id: Mapped[int] = mapped_column(ForeignKey("ontology_entities.id"), index=True)
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    props: Mapped[Any] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(24), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


class OntologyAudit(Base):
    __tablename__ = "ontology_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    actor_name: Mapped[str] = mapped_column(String(64), default="system")
    action: Mapped[str] = mapped_column(String(32))  # create/update/delete/discover
    target_kind: Mapped[str] = mapped_column(String(24), default="entity")  # entity/relation/type
    target_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    summary: Mapped[str] = mapped_column(String(255), default="")
    before: Mapped[Any] = mapped_column(JSON, default=dict)
    after: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


# --------------------------------------------------------------------------- #
# Agent Harness / Skill
# --------------------------------------------------------------------------- #
SKILL_STAGES = ("extract", "recommend", "talktrack", "routing", "closure")


class Skill(Base):
    """SKILL.md 技能文档：渐进加载，编辑→发布→下一单生效。"""

    __tablename__ = "skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(96), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(String(512), default="")  # 一句话简介（常驻上下文）
    stage: Mapped[str] = mapped_column(String(32), index=True)  # extract/recommend/talktrack/routing/closure
    body_md: Mapped[str] = mapped_column(Text, default="")  # SKILL.md 正文（按需加载）
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft/published/archived
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    updated_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


class SkillVersion(Base):
    __tablename__ = "skill_versions"
    __table_args__ = (UniqueConstraint("skill_id", "version", name="uq_skill_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    skill_id: Mapped[int] = mapped_column(ForeignKey("skills.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    body_md: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(String(512), default="")
    changelog: Mapped[str] = mapped_column(String(255), default="")
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# --------------------------------------------------------------------------- #
# Agent 运行与可观测
# --------------------------------------------------------------------------- #
class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    ticket_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    ticket_no: Mapped[str] = mapped_column(String(32), default="", index=True)
    event_type: Mapped[str] = mapped_column(String(48), default="")
    chain: Mapped[str] = mapped_column(String(32), default="recommend")  # recommend/closure
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/success/failed/skipped
    current_agent: Mapped[str] = mapped_column(String(32), default="")
    steps_count: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AgentStep(Base):
    __tablename__ = "agent_steps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    agent: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(16), default="success")
    input_summary: Mapped[str] = mapped_column(Text, default="")
    output: Mapped[Any] = mapped_column(JSON, default=dict)
    model: Mapped[str] = mapped_column(String(64), default="")
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class AIFeedback(Base):
    """采纳/驳回 → DPO 偏好对原料。"""

    __tablename__ = "ai_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_id: Mapped[int] = mapped_column(Integer, index=True)
    ticket_no: Mapped[str] = mapped_column(String(32), index=True)
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    decision: Mapped[str] = mapped_column(String(16))  # adopt / reject
    reason: Mapped[str] = mapped_column(Text, default="")
    chosen: Mapped[Any] = mapped_column(JSON, default=dict)
    rejected: Mapped[Any] = mapped_column(JSON, default=dict)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class AgentMetricSnapshot(Base):
    """Agent 层定期上报的聚合指标（大屏/趋势）。"""

    __tablename__ = "agent_metric_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bucket: Mapped[str] = mapped_column(String(32), index=True)  # 5m / 1h / 1d
    agent: Mapped[str] = mapped_column(String(32), index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    success: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    avg_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    p95_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(96), unique=True)
    value: Mapped[Any] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


__all__ = [
    "User",
    "DutyRoster",
    "RoleRouting",
    "Ticket",
    "TicketEvent",
    "OperationLog",
    "ProcessedEvent",
    "KnowledgeDoc",
    "KnowledgeChunk",
    "OntologyType",
    "OntologyEntity",
    "OntologyRelation",
    "OntologyAudit",
    "Skill",
    "SkillVersion",
    "AgentRun",
    "AgentStep",
    "AIFeedback",
    "AgentMetricSnapshot",
    "SystemSetting",
    "TICKET_STATUSES",
    "KNOWLEDGE_TYPES",
    "SKILL_STAGES",
]
