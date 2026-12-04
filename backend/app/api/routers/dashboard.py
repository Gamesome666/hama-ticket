"""处理总览大屏：工单吞吐、AI 采纳、5 个 Agent 实时状态与最新处理记录。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from backend.app.core import agent_bridge
from backend.app.core.deps import get_current_user
from common.ai_contract import AGENTS, AGENT_LABELS
from common.db import get_db
from common.models import AgentRun, AgentStep, Ticket, User

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

STATUS_LABELS = {
    "pending": "待处理",
    "processing": "处理中",
    "pending_confirm": "待确认",
    "resolved": "已解决",
    "closed": "已关单",
}


def _ratio(part: int, total: int) -> float:
    return round(part / total, 4) if total else 0.0


def _p95(values: List[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return int(ordered[idx])


@router.get("/overview")
def overview(
    days: int = Query(7, ge=1, le=30),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    total = db.execute(select(func.count(Ticket.id))).scalar() or 0
    status_rows = dict(db.execute(select(Ticket.status, func.count(Ticket.id)).group_by(Ticket.status)).all())
    ai_rows = dict(db.execute(select(Ticket.ai_status, func.count(Ticket.id)).group_by(Ticket.ai_status)).all())

    today = date.today()
    today_created = (
        db.execute(select(func.count(Ticket.id)).where(func.date(Ticket.created_at) == today.isoformat())).scalar()
        or 0
    )
    today_closed = (
        db.execute(select(func.count(Ticket.id)).where(func.date(Ticket.closed_at) == today.isoformat())).scalar()
        or 0
    )

    ai_done = (
        db.execute(select(func.count(Ticket.id)).where(Ticket.ai_status == "done")).scalar() or 0
    )
    adopted = (
        db.execute(select(func.count(Ticket.id)).where(Ticket.ai_adopted.is_(True))).scalar() or 0
    )
    needs_human = (
        db.execute(select(func.count(Ticket.id)).where(Ticket.ai_need_human.is_(True))).scalar() or 0
    )
    latencies = [
        int(x)
        for x in db.execute(
            select(Ticket.ai_latency_ms).where(Ticket.ai_latency_ms.is_not(None), Ticket.ai_latency_ms > 0)
        )
        .scalars()
        .all()
    ]
    tokens = db.execute(select(func.coalesce(func.sum(Ticket.ai_tokens), 0))).scalar() or 0

    run_total = db.execute(select(func.count(AgentRun.id))).scalar() or 0
    run_ok = db.execute(select(func.count(AgentRun.id)).where(AgentRun.status == "success")).scalar() or 0
    run_failed = db.execute(select(func.count(AgentRun.id)).where(AgentRun.status == "failed")).scalar() or 0
    run_running = db.execute(select(func.count(AgentRun.id)).where(AgentRun.status == "running")).scalar() or 0
    chains = dict(db.execute(select(AgentRun.chain, func.count(AgentRun.id)).group_by(AgentRun.chain)).all())

    tickets = db.execute(select(Ticket)).scalars().all()
    saved_minutes = 0
    for t in tickets:
        if t.ai_status == "done":
            saved_minutes += 12 if t.ai_adopted else 6

    # 近 N 天趋势
    start = datetime.utcnow() - timedelta(days=days - 1)
    created_rows = dict(
        db.execute(
            select(func.date(Ticket.created_at), func.count(Ticket.id))
            .where(Ticket.created_at >= start)
            .group_by(func.date(Ticket.created_at))
        ).all()
    )
    closed_rows = dict(
        db.execute(
            select(func.date(Ticket.closed_at), func.count(Ticket.id))
            .where(Ticket.closed_at.is_not(None), Ticket.closed_at >= start)
            .group_by(func.date(Ticket.closed_at))
        ).all()
    )
    series = []
    for i in range(days):
        d = (start.date() + timedelta(days=i)).isoformat()
        series.append(
            {
                "date": d,
                "created": int(created_rows.get(d, 0)),
                "closed": int(closed_rows.get(d, 0)),
            }
        )

    return {
        "ok": True,
        "tickets": {
            "total": int(total),
            "today_created": int(today_created),
            "today_closed": int(today_closed),
            "by_status": [
                {"status": code, "label": STATUS_LABELS.get(code, code), "count": int(status_rows.get(code, 0))}
                for code in STATUS_LABELS
            ],
            "ai": {
                "queued": int(ai_rows.get("queued", 0)),
                "processing": int(ai_rows.get("processing", 0)),
                "done": int(ai_done),
                "failed": int(ai_rows.get("failed", 0)),
                "none": int(ai_rows.get("none", 0)),
                "adopted": int(adopted),
                "needs_human": int(needs_human),
                "adopt_rate": _ratio(adopted, ai_done),
                "avg_latency_ms": int(sum(latencies) / len(latencies)) if latencies else 0,
                "p95_latency_ms": _p95(latencies),
                "tokens": int(tokens),
            },
        },
        "runs": {
            "total": int(run_total),
            "success": int(run_ok),
            "failed": int(run_failed),
            "running": int(run_running),
            "success_rate": _ratio(run_ok, run_total),
            "by_chain": [{"chain": k, "count": int(v)} for k, v in chains.items() if k],
        },
        "efficiency": {
            "human_minutes_saved": int(saved_minutes),
            "human_hours_saved": round(saved_minutes / 60, 1),
            "auto_resolved": int(adopted),
        },
        "series": series,
    }


@router.get("/agents")
def agents(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    # latency_ms<=0 视为「未测得」（老数据/极快步骤），不参与均值与 P95，否则会把平均值拉成 0
    measured = AgentStep.latency_ms > 0
    rows = db.execute(
        select(
            AgentStep.agent,
            func.count(AgentStep.id),
            func.sum(case((AgentStep.status == "success", 1), else_=0)),
            func.sum(case((AgentStep.status != "success", 1), else_=0)),
            func.avg(case((measured, AgentStep.latency_ms), else_=None)),
            func.coalesce(func.sum(AgentStep.tokens), 0),
        ).group_by(AgentStep.agent)
    ).all()
    agg = {
        r[0]: {
            "total": int(r[1] or 0),
            "success": int(r[2] or 0),
            "failed": int(r[3] or 0),
            "avg_latency_ms": int(r[4] or 0),
            "tokens": int(r[5] or 0),
        }
        for r in rows
    }
    lat_all: Dict[str, List[int]] = {}
    for agent, latency in db.execute(
        select(AgentStep.agent, AgentStep.latency_ms).where(measured)
    ).all():
        lat_all.setdefault(agent, []).append(int(latency))
    last: Dict[str, AgentStep] = {}
    for step in db.execute(select(AgentStep).order_by(AgentStep.id.desc()).limit(400)).scalars().all():
        last.setdefault(step.agent, step)

    health = agent_bridge.agent_health()
    items = []
    for code in AGENTS:
        a = agg.get(code, {"total": 0, "success": 0, "failed": 0, "avg_latency_ms": 0, "tokens": 0})
        step = last.get(code)
        items.append(
            {
                "agent": code,
                "label": AGENT_LABELS.get(code, code),
                "status": "idle" if a["total"] == 0 else ("running" if health.get("ok") else "offline"),
                "total": a["total"],
                "success": a["success"],
                "failed": a["failed"],
                "success_rate": _ratio(a["success"], a["total"]),
                "avg_latency_ms": a["avg_latency_ms"],
                "p95_latency_ms": _p95(lat_all.get(code, [])),
                "tokens": a["tokens"],
                "last_at": step.created_at.isoformat() if step is not None and step.created_at else None,
                "last_ticket_no": step.input_summary[:32] if step is not None else None,
            }
        )
    return {"ok": True, "health": health, "items": items}


@router.get("/recent")
def recent(
    limit: int = Query(15, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    runs = db.execute(select(AgentRun).order_by(AgentRun.id.desc()).limit(limit)).scalars().all()
    tickets = db.execute(select(Ticket).order_by(Ticket.updated_at.desc()).limit(limit)).scalars().all()
    steps = db.execute(select(AgentStep).order_by(AgentStep.id.desc()).limit(limit * 3)).scalars().all()
    return {
        "ok": True,
        "runs": [
            {
                "id": r.id,
                "trace_id": r.trace_id,
                "ticket_no": r.ticket_no,
                "chain": r.chain,
                "status": r.status,
                "current_agent": r.current_agent,
                "steps_count": r.steps_count,
                "latency_ms": r.latency_ms,
                "tokens": r.tokens,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in runs
        ],
        "steps": [
            {
                "id": s.id,
                "run_id": s.run_id,
                "agent": s.agent,
                "agent_label": AGENT_LABELS.get(s.agent, s.agent),
                "status": s.status,
                "latency_ms": s.latency_ms,
                "tokens": s.tokens,
                "created_at": s.created_at.isoformat() if s.created_at else None,
            }
            for s in steps
        ],
        "tickets": [
            {
                "ticket_no": t.ticket_no,
                "title": t.title,
                "status": t.status,
                "ai_status": t.ai_status,
                "ai_business_line": t.ai_business_line,
                "ai_problem_type": t.ai_problem_type,
                "ai_confidence": t.ai_confidence,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            }
            for t in tickets
        ],
    }
