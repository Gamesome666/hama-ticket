"""AI 分析结果观测：运行记录、步骤轨迹、指标、队列水位、人工反馈。"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.core import agent_bridge
from backend.app.core.deps import Pagination, get_current_user, paginate
from backend.app.services import ticket_service as svc
from common.db import get_db
from common.models import AIFeedback, AgentRun, AgentStep, Ticket, User
from common.ontology import name_of

router = APIRouter(prefix="/api/ai", tags=["ai"])


def _run_out(run: AgentRun) -> Dict[str, Any]:
    return {
        "id": run.id,
        "trace_id": run.trace_id,
        "ticket_no": run.ticket_no,
        "event_type": run.event_type,
        "chain": run.chain,
        "status": run.status,
        "current_agent": run.current_agent,
        "steps_count": run.steps_count,
        "latency_ms": run.latency_ms,
        "tokens": run.tokens,
        "error": run.error or "",
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


def _step_out(step: AgentStep) -> Dict[str, Any]:
    return {
        "id": step.id,
        "agent": step.agent,
        "status": step.status,
        "input_summary": step.input_summary,
        "output": step.output or {},
        "model": step.model or "",
        "tokens": step.tokens,
        "latency_ms": step.latency_ms,
        "error": step.error or "",
        "created_at": step.created_at.isoformat() if step.created_at else None,
    }


@router.get("/runs")
def list_runs(
    status: str = "",
    agent: str = "",
    chain: str = "",
    keyword: str = "",
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    stmt = select(AgentRun)
    if status:
        stmt = stmt.where(AgentRun.status == status)
    if chain:
        stmt = stmt.where(AgentRun.chain == chain)
    if agent:
        stmt = stmt.where(AgentRun.current_agent == agent)
    if keyword:
        stmt = stmt.where(AgentRun.ticket_no.like(f"%{keyword}%"))
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(stmt.order_by(AgentRun.id.desc()).offset(pg.offset).limit(pg.limit)).scalars().all()
    )
    return paginate([_run_out(r) for r in rows], total, pg.page, pg.page_size)


@router.get("/runs/{run_id}")
def run_detail(
    run_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    run = db.get(AgentRun, run_id)
    if run is None:
        raise HTTPException(404, "运行记录不存在")
    steps = db.execute(
        select(AgentStep).where(AgentStep.run_id == run_id).order_by(AgentStep.id)
    ).scalars().all()
    payload = _run_out(run)
    payload["steps"] = [_step_out(s) for s in steps]
    return payload


class FeedbackIn(BaseModel):
    ticket_no: str
    decision: str = "adopt"  # adopt | reject | partial
    reason: str = ""
    run_id: Optional[int] = None


@router.post("/feedback")
def create_feedback(
    body: FeedbackIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """记录采纳/驳回偏好信号（数据飞轮的燃料），采纳同时触发自动派单。"""
    ticket = db.execute(
        select(Ticket).where(Ticket.ticket_no == body.ticket_no)
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(404, "工单不存在")
    if body.decision == "adopt":
        result = svc.adopt_ai(db, user, ticket, body.reason)
        if not result.get("ok"):
            db.rollback()
            raise HTTPException(409, result.get("detail", "无法采纳"))
    else:
        result = svc.reject_ai(db, user, ticket, body.reason)
        if not result.get("ok"):
            db.rollback()
            raise HTTPException(409, result.get("detail", "无法驳回"))
    feedback = AIFeedback(
        ticket_id=ticket.id,
        ticket_no=ticket.ticket_no,
        run_id=body.run_id,
        decision=body.decision,
        reason=body.reason,
        chosen=ticket.ai_solution,
        rejected=None if body.decision == "adopt" else ticket.ai_solution,
        actor_id=user.id,
    )
    db.add(feedback)
    db.commit()
    return {"ok": True, "feedback_id": feedback.id, "decision": body.decision}


@router.get("/feedback")
def list_feedback(
    decision: str = "",
    pg: Pagination = Depends(),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    stmt = select(AIFeedback)
    if decision:
        stmt = stmt.where(AIFeedback.decision == decision)
    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = (
        db.execute(stmt.order_by(AIFeedback.id.desc()).offset(pg.offset).limit(pg.limit)).scalars().all()
    )
    items = [
        {
            "id": r.id,
            "ticket_no": r.ticket_no,
            "decision": r.decision,
            "reason": r.reason or "",
            "actor_id": r.actor_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return paginate(items, total, pg.page, pg.page_size)


@router.get("/metrics")
def metrics(
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """三阶段指标：分类准确率（采纳率代理）、前端延迟（P95）、成本（token）。"""
    since = datetime.utcnow() - timedelta(days=days)
    steps = db.execute(select(AgentStep).where(AgentStep.created_at >= since)).scalars().all()
    runs = db.execute(select(AgentRun).where(AgentRun.created_at >= since)).scalars().all()

    by_agent: Dict[str, Dict[str, Any]] = {}
    for step in steps:
        bucket = by_agent.setdefault(
            step.agent,
            {"agent": step.agent, "total": 0, "failed": 0, "latencies": [], "tokens": 0},
        )
        bucket["total"] += 1
        if step.status != "success":
            bucket["failed"] += 1
        bucket["latencies"].append(step.latency_ms or 0)
        bucket["tokens"] += step.tokens or 0

    agents: List[Dict[str, Any]] = []
    for name, bucket in by_agent.items():
        lat = sorted(bucket.pop("latencies"))
        bucket["avg_latency_ms"] = int(statistics.mean(lat)) if lat else 0
        bucket["p95_latency_ms"] = lat[int(len(lat) * 0.95) - 1] if lat else 0
        bucket["success_rate"] = round(1 - bucket["failed"] / bucket["total"], 4) if bucket["total"] else 0
        agents.append(bucket)

    total_runs = len(runs)
    success_runs = len([r for r in runs if r.status == "success"])
    adopted = db.execute(
        select(func.count(AIFeedback.id)).where(
            AIFeedback.decision == "adopt", AIFeedback.created_at >= since
        )
    ).scalar() or 0
    rejected = db.execute(
        select(func.count(AIFeedback.id)).where(
            AIFeedback.decision == "reject", AIFeedback.created_at >= since
        )
    ).scalar() or 0
    latencies = sorted(r.latency_ms or 0 for r in runs)

    # 按天趋势
    series: Dict[str, Dict[str, int]] = {}
    for run in runs:
        key = run.created_at.strftime("%Y-%m-%d") if run.created_at else "-"
        row = series.setdefault(key, {"date": key, "runs": 0, "success": 0})
        row["runs"] += 1
        if run.status == "success":
            row["success"] += 1

    return {
        "days": days,
        "runs": {
            "total": total_runs,
            "success": success_runs,
            "failed": total_runs - success_runs,
            "success_rate": round(success_runs / total_runs, 4) if total_runs else 0,
            "avg_latency_ms": int(statistics.mean(latencies)) if latencies else 0,
            "p95_latency_ms": latencies[int(len(latencies) * 0.95) - 1] if latencies else 0,
            "tokens": sum(r.tokens or 0 for r in runs),
        },
        "agents": sorted(agents, key=lambda a: a["agent"]),
        "adoption": {
            "adopted": adopted,
            "rejected": rejected,
            "adopt_rate": round(adopted / (adopted + rejected), 4) if (adopted + rejected) else 0,
        },
        "series": sorted(series.values(), key=lambda r: r["date"]),
    }


@router.get("/queue")
def queue(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """AI 处理队列水位：工单侧状态分布 + Agent 侧运行中数量。"""
    rows = db.execute(select(Ticket.ai_status, func.count(Ticket.id)).group_by(Ticket.ai_status)).all()
    by_ai_status = {(k or "none"): v for k, v in rows}
    running = db.execute(
        select(func.count(AgentRun.id)).where(AgentRun.status == "running")
    ).scalar() or 0
    status = agent_bridge.agent_health()
    return {
        "ok": True,
        "tickets": by_ai_status,
        "running_runs": running,
        "agent": status,
    }
