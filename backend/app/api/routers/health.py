"""健康检查与全局元数据（前端下拉框的数据源）。"""
from __future__ import annotations

import time

from fastapi import APIRouter
from sqlalchemy import text

from backend.app.core.agent_bridge import agent_health, agent_status
from common.config import settings
from common.db import get_engine, get_session_factory
from common.ontology import ENTITY_TYPES, RELATION_TYPES, ROLE_LABELS, STATIC_ENTITIES
from common.models import TICKET_STATUSES

router = APIRouter(prefix="/api", tags=["system"])

STATUS_LABELS = {
    "pending": "待处理",
    "processing": "处理中",
    "pending_confirm": "待确认",
    "resolved": "已解决",
    "closed": "已关单",
}

PRIORITY_LABELS = {"low": "低", "normal": "普通", "high": "高", "urgent": "紧急"}


@router.get("/health")
def health() -> dict:
    db_ok = True
    db_error = ""
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover
        db_ok, db_error = False, str(exc)

    from backend.app.main import STATE

    return {
        "status": "ok" if db_ok else "degraded",
        "app": settings.app_name,
        "env": settings.env,
        "version": "1.0.0",
        "uptime_seconds": round(time.time() - STATE.get("started_at", time.time()), 1),
        "database": {"ok": db_ok, "dialect": "sqlite" if settings.sqlite else "mysql", "error": db_error},
        "event_bus": {"kafka": bool(settings.kafka_bootstrap), "mode": "kafka" if settings.kafka_bootstrap else "memory"},
        "agent": agent_health(),
        "llm": {"mode": settings.llm_mode, "model": settings.llm_model, "base_url": settings.llm_base_url},
        "missing_routers": STATE.get("missing_routers", []),
    }


@router.get("/meta")
def meta() -> dict:
    """全局枚举：前端所有下拉/标签都从这里取，避免两边写死。"""
    return {
        "statuses": [{"value": s, "label": STATUS_LABELS.get(s, s)} for s in TICKET_STATUSES],
        "priorities": [{"value": k, "label": v} for k, v in PRIORITY_LABELS.items()],
        "roles": [{"value": k, "label": v} for k, v in ROLE_LABELS.items()],
        "entity_types": [{"code": t.code, "name": t.name, "description": t.description} for t in ENTITY_TYPES],
        "relation_types": [{"code": t.code, "name": t.name, "description": t.description} for t in RELATION_TYPES],
        "business_lines": [
            {"code": c, "name": n} for c, n, _ in STATIC_ENTITIES["business_line"]
        ],
        "problem_types": [
            {"code": c, "name": n} for c, n, _ in STATIC_ENTITIES["problem_category"]
        ],
        "device_models": [{"code": c, "name": n} for c, n, _ in STATIC_ENTITIES["device_model"]],
        "app_versions": [{"code": c, "name": n} for c, n, _ in STATIC_ENTITIES["app_version"]],
        "sources": [
            {"value": "app", "label": "App 内反馈"},
            {"value": "phone", "label": "电话客服"},
            {"value": "web", "label": "官网工单"},
            {"value": "wechat", "label": "微信客服"},
        ],
        "skill_stages": [
            {"value": "extract", "label": "内容提取"},
            {"value": "recommend", "label": "方案推荐"},
            {"value": "talktrack", "label": "分类话术"},
            {"value": "routing", "label": "派单路由"},
            {"value": "closure", "label": "关单判定"},
        ],
        "agent_labels": {
            "classify": "分流分类 Agent",
            "extract": "内容提取 Agent",
            "recommend": "方案推荐 Agent",
            "talktrack": "分类话术 Agent",
            "deposit": "经验沉淀 Agent",
            "writeback": "方案回流消费者",
        },
    }


@router.get("/agent/status")
def agent_status_endpoint() -> dict:
    return agent_status()
