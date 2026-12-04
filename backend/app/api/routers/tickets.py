"""工单接口：建单立即返回（不等 AI），AI 结果由回流消费者异步写回。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.core.deps import Pagination, in_roles, paginate
from backend.app.core.deps import get_current_user
from backend.app.schemas.tickets import (
    AdoptRequest,
    CommentCreate,
    RejectRequest,
    TicketCreate,
    TicketPatch,
)
from backend.app.services import ticket_service as svc
from common.db import get_db
from common.models import AgentRun, AgentStep, AIFeedback, OperationLog, Ticket, TicketEvent, User

router = APIRouter(prefix="/api/tickets", tags=["tickets"])


def _get_ticket(db: Session, ticket_no: str) -> Ticket:
    ticket = db.execute(select(Ticket).where(Ticket.ticket_no == ticket_no)).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    return ticket


@router.get("")
def list_tickets(
    status: Optional[str] = None,
    business_line: Optional[str] = None,
    problem_type: Optional[str] = None,
    priority: Optional[str] = None,
    source: Optional[str] = None,
    assignee_id: Optional[int] = None,
    ai_status: Optional[str] = None,
    ai_needs_human: Optional[bool] = None,
    keyword: Optional[str] = None,
    mine: bool = False,
    sort: str = "-created_at",
    page: Pagination = Depends(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    filters = {
        "status": status,
        "business_line": business_line,
        "problem_type": problem_type,
        "priority": priority,
        "source": source,
        "assignee_id": assignee_id,
        "ai_status": ai_status,
        "ai_needs_human": ai_needs_human,
        "keyword": keyword,
        "mine": mine,
        "user_id": user.id,
    }
    rows, total = svc.list_tickets(db, filters, page.offset, page.limit, sort)
    return paginate([svc.ticket_brief(t) for t in rows], total, page.page, page.page_size)


@router.post("")
def create_ticket(
    body: TicketCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if user.role not in ("admin", "customer_service", "content_ops"):
        raise HTTPException(status_code=403, detail="当前角色不能建单")
    ticket = svc.create_ticket(db, user, body.model_dump())
    db.commit()
    db.refresh(ticket)
    return svc.ticket_detail(db, ticket)


@router.get("/{ticket_no}")
def get_ticket(
    ticket_no: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    return svc.ticket_detail(db, _get_ticket(db, ticket_no))


@router.patch("/{ticket_no}")
def patch_ticket(
    ticket_no: str,
    body: TicketPatch,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    ticket = _get_ticket(db, ticket_no)
    changed = svc.apply_update(db, user, ticket, body.model_dump(exclude_unset=True))
    db.commit()
    db.refresh(ticket)
    data = svc.ticket_detail(db, ticket)
    data["changed_fields"] = changed
    return data


@router.post("/{ticket_no}/comments")
def add_comment(
    ticket_no: str,
    body: CommentCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    ticket = _get_ticket(db, ticket_no)
    row = svc.add_comment(db, user, ticket, body.content, body.internal)
    db.commit()
    return row


@router.post("/{ticket_no}/adopt")
def adopt(
    ticket_no: str,
    body: AdoptRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if not in_roles(user, ("admin", "customer_service", "content_ops")):
        raise HTTPException(status_code=403, detail="当前角色不能采纳 AI 建议")
    ticket = _get_ticket(db, ticket_no)
    result = svc.adopt_ai(db, user, ticket, body.note)
    if not result.get("ok"):
        db.rollback()
        raise HTTPException(status_code=409, detail=result["detail"])
    db.commit()
    db.refresh(ticket)
    return result


@router.post("/{ticket_no}/reject")
def reject(
    ticket_no: str,
    body: RejectRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    ticket = _get_ticket(db, ticket_no)
    result = svc.reject_ai(db, user, ticket, body.reason)
    db.commit()
    db.refresh(ticket)
    return result


@router.post("/{ticket_no}/reanalyze")
def reanalyze(
    ticket_no: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    ticket = _get_ticket(db, ticket_no)
    result = svc.reanalyze(db, user, ticket)
    db.commit()
    return result


@router.get("/{ticket_no}/timeline")
def timeline(
    ticket_no: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    ticket = _get_ticket(db, ticket_no)
    events = db.execute(
        select(TicketEvent).where(TicketEvent.ticket_id == ticket.id).order_by(TicketEvent.id)
    ).scalars().all()
    logs = db.execute(
        select(OperationLog).where(OperationLog.ticket_id == ticket.id).order_by(OperationLog.id)
    ).scalars().all()
    runs = db.execute(
        select(AgentRun).where(AgentRun.ticket_id == ticket.id).order_by(AgentRun.id)
    ).scalars().all()
    return {
        "events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "idempotency_key": e.idempotency_key,
                "status": e.status,
                "attempts": e.attempts,
                "created_at": e.created_at.isoformat() if e.created_at else None,
                "sent_at": e.sent_at.isoformat() if e.sent_at else None,
            }
            for e in events
        ],
        "logs": [
            {
                "id": l.id,
                "action": l.action,
                "actor_name": l.actor_name,
                "detail": l.detail,
                "meta": l.meta or {},
                "created_at": l.created_at.isoformat() if l.created_at else None,
            }
            for l in logs
        ],
        "runs": [
            {
                "id": r.id,
                "trace_id": r.trace_id,
                "chain": r.chain,
                "status": r.status,
                "steps_count": r.steps_count,
                "latency_ms": r.latency_ms,
                "tokens": r.tokens,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in runs
        ],
    }


@router.get("/{ticket_no}/ai")
def ai_detail(
    ticket_no: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    ticket = _get_ticket(db, ticket_no)
    runs = db.execute(
        select(AgentRun).where(AgentRun.ticket_id == ticket.id).order_by(AgentRun.id.desc()).limit(5)
    ).scalars().all()
    run_payload = []
    for run in runs:
        steps = db.execute(
            select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.id)
        ).scalars().all()
        run_payload.append(
            {
                "id": run.id,
                "trace_id": run.trace_id,
                "chain": run.chain,
                "status": run.status,
                "latency_ms": run.latency_ms,
                "tokens": run.tokens,
                "created_at": run.created_at.isoformat() if run.created_at else None,
                "steps": [
                    {
                        "agent": s.agent,
                        "status": s.status,
                        "latency_ms": s.latency_ms,
                        "tokens": s.tokens,
                        "model": s.model,
                        "output": s.output,
                        "input_summary": s.input_summary,
                        "error": s.error,
                    }
                    for s in steps
                ],
            }
        )
    feedback = db.execute(
        select(AIFeedback).where(AIFeedback.ticket_id == ticket.id).order_by(AIFeedback.id.desc())
    ).scalars().all()
    return {
        "card": svc.ai_card(ticket),
        "runs": run_payload,
        "feedback": [
            {
                "id": f.id,
                "decision": f.decision,
                "reason": f.reason,
                "chosen": f.chosen,
                "rejected": f.rejected,
                "created_at": f.created_at.isoformat() if f.created_at else None,
            }
            for f in feedback
        ],
    }
