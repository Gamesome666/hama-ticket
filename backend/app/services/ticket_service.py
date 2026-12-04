"""工单领域服务：建单/改单/关单、AI 卡片采纳与驳回、确定性派单。

所有写操作与事件登记同事务：业务侧只写库，事件由 outbox dispatcher 投递，
页面永远不被 AI 阻塞。
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.services.event_outbox import enqueue_event
from common.models import (
    AIFeedback,
    AgentRun,
    DutyRoster,
    OperationLog,
    RoleRouting,
    Ticket,
    TicketEvent,
    User,
)
from common.ontology import ROLE_LABELS, name_of
from common.ids import next_ticket_no

log = logging.getLogger("hm.ticket")

STATUS_LABELS = {
    "pending": "待处理",
    "processing": "处理中",
    "pending_confirm": "待确认",
    "resolved": "已解决",
    "closed": "已关单",
}
PAID_LINES = {"payment_issue", "account_security"}
VERDICT_LABELS = {
    "resolved": "已真正解决",
    "unresolved": "未真正解决",
    "unknown": "无法判定",
}


def verdict_code(raw: Any) -> str:
    """闭环判定归一化：兼容历史布尔值（SQLite 里存成 '1'/'0'）与 code。"""
    if isinstance(raw, bool):
        return "resolved" if raw else "unresolved"
    text = str(raw or "").strip().lower()
    if text in ("1", "true", "resolved"):
        return "resolved"
    if text in ("0", "false", "unresolved"):
        return "unresolved"
    return "unknown" if text else ""


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if isinstance(value, datetime) else None


def function_module_of(problem_type: str) -> str:
    """问题类别 → 功能模块（本体 INVOLVES_MODULE 边的轻量投影，免查库）。"""
    from common.ontology import STATIC_RELATIONS

    for rel, frm, to, _w in STATIC_RELATIONS:
        if rel == "INVOLVES_MODULE" and frm == problem_type:
            return name_of(to) or to
    return ""


def ticket_brief(ticket: Ticket) -> dict:
    return {
        "id": ticket.id,
        "ticket_no": ticket.ticket_no,
        "title": ticket.title,
        "status": ticket.status,
        "status_label": STATUS_LABELS.get(ticket.status, ticket.status),
        "priority": ticket.priority,
        "source": ticket.source,
        "business_line": ticket.business_line,
        "business_line_label": name_of(ticket.business_line) or ticket.business_line,
        "problem_type": ticket.problem_type,
        "problem_type_label": name_of(ticket.problem_type) or ticket.problem_type,
        "ai_status": ticket.ai_status,
        "ai_confidence": round(ticket.ai_confidence or 0.0, 3),
        "ai_need_human": ticket.ai_need_human,
        "ai_adopted": ticket.ai_adopted,
        "ai_business_line": ticket.ai_business_line,
        "ai_business_line_label": name_of(ticket.ai_business_line) or ticket.ai_business_line,
        "ai_problem_type": ticket.ai_problem_type,
        "ai_problem_type_label": name_of(ticket.ai_problem_type) or ticket.ai_problem_type,
        "assignee_id": ticket.assignee_id,
        "assignee_role": ticket.assignee_role,
        "created_at": _iso(ticket.created_at),
        "updated_at": _iso(ticket.updated_at),
    }


def ai_card(ticket: Ticket) -> dict:
    verdict = verdict_code(ticket.ai_verdict)
    steps = ticket.ai_solution or []
    if isinstance(steps, dict):
        steps = steps.get("steps", [])
    normalized = []
    for i, step in enumerate(steps):
        if isinstance(step, dict):
            normalized.append({"step": step.get("step", i + 1), "action": step.get("action", ""), "owner": step.get("owner", "")})
        else:
            normalized.append({"step": i + 1, "action": str(step), "owner": ""})
    return {
        "status": ticket.ai_status,
        "chain": ticket.ai_chain,
        "business_line": ticket.ai_business_line,
        "business_line_label": name_of(ticket.ai_business_line) or ticket.ai_business_line,
        "problem_type": ticket.ai_problem_type,
        "problem_type_label": name_of(ticket.ai_problem_type) or ticket.ai_problem_type,
        "confidence": round(ticket.ai_confidence or 0.0, 3),
        "needs_human": ticket.ai_need_human,
        "summary": ticket.ai_summary or "",
        "solution": normalized,
        "evidence": ticket.ai_evidence or [],
        "talk_track": ticket.ai_talk_track or "",
        "verdict": verdict,
        "verdict_label": VERDICT_LABELS.get(verdict, ""),
        "verdict_next": {"resolved": "deposit", "unresolved": "talktrack"}.get(verdict, ""),
        "model": ticket.ai_model or "",
        "adopted": ticket.ai_adopted,
        "adopted_by": ticket.ai_adopted_by,
        "adopted_at": _iso(ticket.ai_adopted_at),
        "updated_at": _iso(ticket.ai_updated_at),
        "trace_id": ticket.ai_trace_id or "",
    }


def ticket_detail(db: Session, ticket: Ticket) -> dict:
    assignee = db.get(User, ticket.assignee_id) if ticket.assignee_id else None
    creator = db.get(User, ticket.created_by) if ticket.created_by else None
    run = None
    if ticket.ai_trace_id:
        run = db.execute(
            select(AgentRun).where(AgentRun.trace_id == ticket.ai_trace_id).order_by(AgentRun.id.desc())
        ).scalars().first()
    data = ticket_brief(ticket)
    data.update(
        {
            "content": ticket.content,
            "reporter_name": ticket.reporter_name,
            "reporter_contact": ticket.reporter_contact,
            "device_model": ticket.device_model,
            "app_version": ticket.app_version,
            "team": ticket.team,
            "function_module": function_module_of(ticket.problem_type or ticket.ai_problem_type),
            "resolution": ticket.resolution_note or "",
            "extra_info": ticket.extra_info or {},
            "closed_at": _iso(ticket.closed_at),
            "version": ticket.version,
            "assignee_name": assignee.display_name if assignee else "",
            "assignee_role_label": ROLE_LABELS.get(ticket.assignee_role, ticket.assignee_role),
            "created_by_name": creator.display_name if creator else "",
            "ai": ai_card(ticket),
            "ai_latency_ms": run.latency_ms if run else 0,
            "ai_tokens": run.tokens if run else 0,
            "trace_id": ticket.ai_trace_id or "",
        }
    )
    return data


# --------------------------------------------------------------------------- #
# 事件
# --------------------------------------------------------------------------- #
def snapshot_dict(ticket: Ticket) -> Dict[str, Any]:
    from common.events import snapshot_from_orm

    return snapshot_from_orm(ticket).model_dump(mode="json")


def emit(db: Session, ticket: Ticket, before: Optional[Dict[str, Any]], changed: List[str]) -> TicketEvent:
    row = enqueue_event(db, ticket, before=before, changed_fields=changed)
    ticket.ai_status = "queued"
    return row


# --------------------------------------------------------------------------- #
# 建单 / 改单
# --------------------------------------------------------------------------- #
def _is_ticket_no_conflict(exc: IntegrityError) -> bool:
    """只重试「工单号撞号」，其它完整性错误照旧抛出去（不要吞掉真问题）。"""
    text = f"{exc.orig or ''} {exc}"
    return "ticket_no" in text


def create_ticket(db: Session, actor: User, payload: Dict[str, Any]) -> Ticket:
    """建单。工单号在并发下可能撞号 —— 压测里 20 并发有 3.27% 报 500。

    号码生成的串行化在 `common/ids.next_ticket_no`（进程锁 + 行锁）；
    这里再兜一层有限重试，覆盖 SQLite（无 FOR UPDATE）与跨副本的极端窗口。
    """
    last: Optional[IntegrityError] = None
    for attempt in range(5):
        try:
            return _create_ticket_once(db, actor, payload)
        except IntegrityError as exc:
            if not _is_ticket_no_conflict(exc):
                raise
            last = exc
            db.rollback()
            log.warning("工单号撞号，第 %s 次重试：%s", attempt + 1, exc.orig)
            time.sleep(0.005 * (attempt + 1))
    raise last  # pragma: no cover - 5 次都撞号的概率可忽略


def _create_ticket_once(db: Session, actor: User, payload: Dict[str, Any]) -> Ticket:
    ticket = Ticket(
        ticket_no=next_ticket_no(db),
        title=payload.get("title", "").strip()[:255] or "（无标题）",
        content=payload.get("content", "").strip(),
        source=payload.get("source", "app"),
        reporter_name=payload.get("reporter_name", "") or (actor.display_name if actor else ""),
        reporter_contact=payload.get("user_contact", ""),
        device_model=payload.get("device_model", ""),
        app_version=payload.get("app_version", ""),
        business_line=payload.get("business_line", "") or "",
        problem_type=payload.get("problem_type", "") or "",
        priority=payload.get("priority", "normal"),
        team=payload.get("team", "客服中心"),
        extra_info=payload.get("extra_info") or {},
        created_by=actor.id if actor else None,
        ai_status="queued",
    )
    db.add(ticket)
    db.flush()
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=actor.id if actor else None,
            actor_name=actor.display_name if actor else "system",
            action="create",
            detail="客服建单，已异步触发 AI 分析",
            meta={"source": ticket.source, "priority": ticket.priority},
        )
    )
    emit(db, ticket, None, ["title", "content", "status"])
    return ticket


def apply_update(db: Session, actor: User, ticket: Ticket, patch: Dict[str, Any]) -> List[str]:
    before = snapshot_dict(ticket)
    changed: List[str] = []
    mapping = {
        "status": "status",
        "priority": "priority",
        "assignee_id": "assignee_id",
        "business_line": "business_line",
        "problem_type": "problem_type",
        "resolution": "resolution_note",
        "resolution_note": "resolution_note",
        "extra_info": "extra_info",
        "team": "team",
    }
    for key, attr in mapping.items():
        if key not in patch or patch[key] is None:
            continue
        value = patch[key]
        if getattr(ticket, attr) != value:
            setattr(ticket, attr, value)
            changed.append(attr)
    if not changed:
        return []
    ticket.version += 1
    if ticket.status == "closed" and ticket.closed_at is None:
        ticket.closed_at = datetime.now()
    if ticket.status in ("processing", "resolved") and ticket.status != "closed":
        ticket.closed_at = None
    if "assignee_id" in changed and ticket.assignee_id:
        user = db.get(User, ticket.assignee_id)
        ticket.assignee_role = user.role if user else ticket.assignee_role
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=actor.id,
            actor_name=actor.display_name,
            action="update",
            detail=f"更新字段：{', '.join(changed)}",
            meta={"patch": {k: patch.get(k) for k in mapping if k in patch}},
        )
    )
    emit(db, ticket, before, changed)
    return changed


def add_comment(db: Session, actor: User, ticket: Ticket, content: str, internal: bool = False) -> dict:
    log_row = OperationLog(
        ticket_id=ticket.id,
        ticket_no=ticket.ticket_no,
        actor_id=actor.id,
        actor_name=actor.display_name,
        action="comment",
        detail=content[:500],
        meta={"internal": internal},
    )
    db.add(log_row)
    db.flush()
    return {
        "id": log_row.id,
        "action": "comment",
        "actor_name": actor.display_name,
        "detail": log_row.detail,
        "created_at": _iso(log_row.created_at),
    }


# --------------------------------------------------------------------------- #
# 派单（确定性状态机）
# --------------------------------------------------------------------------- #
def match_routing(db: Session, business_line: str, problem_type: str) -> Optional[RoleRouting]:
    """精确 (业务线,问题类别) → 通配业务线 → 全通配。绝不猜模型输出。"""
    rules = db.execute(select(RoleRouting).where(RoleRouting.enabled.is_(True))).scalars().all()
    if not rules:
        return None

    def pick(bl: str, pt: str) -> Optional[RoleRouting]:
        cands = [r for r in rules if r.business_line == bl and r.problem_type == pt]
        return min(cands, key=lambda r: r.priority) if cands else None

    return (
        pick(business_line or "", problem_type or "")
        or pick(business_line or "", "*")
        or pick("*", problem_type or "")
        or pick("*", "*")
    )


def duty_user_for(db: Session, team: str, on_date: Optional[date] = None) -> Optional[User]:
    day = on_date or date.today()
    rows = db.execute(
        select(DutyRoster).where(DutyRoster.duty_date == day, DutyRoster.team == team, DutyRoster.status == "on_duty")
    ).scalars().all()
    if not rows:
        rows = db.execute(
            select(DutyRoster).where(DutyRoster.team == team, DutyRoster.status == "on_duty").order_by(DutyRoster.duty_date.desc())
        ).scalars().all()
    for row in rows:
        user = row.user or db.get(User, row.user_id)
        if user and user.is_active:
            return user
    return None


def simulate_routing(db: Session, business_line: str, problem_type: str, needs_human: bool = False) -> dict:
    rule = match_routing(db, business_line, problem_type)
    if rule is None:
        return {
            "target_role": "dev",
            "target_role_label": ROLE_LABELS["dev"],
            "target_team": "产研支撑组",
            "candidates": [],
            "needs_human": True,
            "reason": "没有匹配到派单规则，兜底产研并由人工确认",
        }
    user = duty_user_for(db, rule.target_team)
    candidates = []
    if user:
        candidates.append(
            {"user_id": user.id, "display_name": user.display_name, "shift": "day", "source": "duty_roster"}
        )
    return {
        "target_role": rule.target_role,
        "target_role_label": ROLE_LABELS.get(rule.target_role, rule.target_role),
        "target_team": rule.target_team,
        "rule_priority": rule.priority,
        "candidates": candidates,
        "needs_human": needs_human or not candidates,
        "reason": f"命中规则 ({rule.business_line},{rule.problem_type}) → {rule.target_team}"
        + (f"，当班 {user.display_name}" if user else "，当班无人"),
    }


def auto_assign(db: Session, ticket: Ticket, note_prefix: str = "采纳 AI 建议") -> dict:
    """按 AI/人工分类派单，并把结果写进操作日志。"""
    rule = match_routing(db, ticket.business_line, ticket.problem_type)
    if rule is None:
        return {"assigned": False, "reason": "无匹配派单规则"}
    user = duty_user_for(db, rule.target_team)
    ticket.team = rule.target_team
    ticket.assignee_role = rule.target_role
    if user:
        ticket.assignee_id = user.id
    steps = ai_card(ticket)["solution"]
    summary = "；".join(s["action"] for s in steps[:3]) or (ticket.ai_summary or "")[:120]
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=ticket.ai_adopted_by,
            actor_name="AI 采纳",
            action="assign",
            detail=f"{note_prefix}，按规则派给 {rule.target_team}"
            + (f"（{user.display_name}）" if user else "（当班无人，待手动指派）"),
            meta={
                "target_role": rule.target_role,
                "target_team": rule.target_team,
                "assignee_id": user.id if user else None,
                "solution_summary": summary,
            },
        )
    )
    return {
        "assigned": bool(user),
        "target_role": rule.target_role,
        "target_role_label": ROLE_LABELS.get(rule.target_role, rule.target_role),
        "target_team": rule.target_team,
        "assignee_id": user.id if user else None,
        "assignee_name": user.display_name if user else "",
    }


# --------------------------------------------------------------------------- #
# 采纳 / 驳回
# --------------------------------------------------------------------------- #
def adopt_ai(db: Session, actor: User, ticket: Ticket, note: str = "") -> dict:
    card = ai_card(ticket)
    if ticket.ai_status != "done":
        return {"ok": False, "detail": "AI 尚未产出结果，无法采纳"}
    if card["needs_human"] and not note:
        # 低置信/敏感场景允许采纳，但必须留人工确认说明 —— 与 DPO「不许误导」口径一致
        note = "客服确认采纳（AI 标记需人工介入）"
    ticket.business_line = card["business_line"]
    ticket.problem_type = card["problem_type"]
    ticket.ai_adopted = True
    ticket.ai_adopted_by = actor.id
    ticket.ai_adopted_at = datetime.now()
    if ticket.status == "pending":
        ticket.status = "processing"
    routing = auto_assign(db, ticket)
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=actor.id,
            actor_name=actor.display_name,
            action="adopt",
            detail=f"采纳 AI 建议（置信度 {card['confidence']:.2f}）：{card['summary'][:80]}",
            meta={"note": note, "routing": routing, "solution": card["solution"]},
        )
    )
    db.add(
        AIFeedback(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            decision="adopt",
            reason=note,
            chosen={
                "business_line": card["business_line"],
                "problem_type": card["problem_type"],
                "solution": card["solution"],
                "routing": routing,
            },
            rejected={},
            actor_id=actor.id,
        )
    )
    db.flush()
    return {"ok": True, "ticket": ticket_detail(db, ticket), "routing": routing}


def reject_ai(db: Session, actor: User, ticket: Ticket, reason: str) -> dict:
    card = ai_card(ticket)
    if not reason.strip():
        reason = "客服认为方案不适用"
    ticket.ai_adopted = False
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=actor.id,
            actor_name=actor.display_name,
            action="reject",
            detail=f"驳回 AI 建议：{reason[:120]}",
            meta={"ai": card},
        )
    )
    db.add(
        AIFeedback(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            decision="reject",
            reason=reason[:500],
            chosen={},
            rejected={
                "business_line": card["business_line"],
                "problem_type": card["problem_type"],
                "solution": card["solution"],
                "confidence": card["confidence"],
            },
            actor_id=actor.id,
        )
    )
    ticket.status = "processing" if ticket.status == "pending" else ticket.status
    db.flush()
    return {"ok": True, "ticket": ticket_detail(db, ticket)}


def reanalyze(db: Session, actor: User, ticket: Ticket) -> dict:
    before = snapshot_dict(ticket)
    ticket.ai_status = "queued"
    ticket.version += 1
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=actor.id,
            actor_name=actor.display_name,
            action="reanalyze",
            detail="人工触发重新分析",
        )
    )
    row = enqueue_event(db, ticket, before=before, changed_fields=["ai_status"])
    db.flush()
    return {"ok": True, "event_id": row.event_id, "idempotency_key": row.idempotency_key}


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #
def list_tickets(db: Session, filters: Dict[str, Any], offset: int, limit: int, sort: str = "-created_at") -> tuple[List[Ticket], int]:
    stmt = select(Ticket)
    status = filters.get("status")
    if status:
        if "," in status:
            stmt = stmt.where(Ticket.status.in_([s for s in status.split(",") if s]))
        else:
            stmt = stmt.where(Ticket.status == status)
    for field in ("business_line", "problem_type", "priority", "source", "assignee_id", "ai_status"):
        value = filters.get(field)
        if value not in (None, "", "all"):
            column = getattr(Ticket, field)
            if field == "assignee_id":
                stmt = stmt.where(column == int(value))
            else:
                stmt = stmt.where(column == value)
    keyword = filters.get("keyword")
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            or_(Ticket.title.like(like), Ticket.content.like(like), Ticket.ticket_no.like(like))
        )
    if filters.get("ai_needs_human") in (True, "true", "1", 1):
        stmt = stmt.where(Ticket.ai_need_human.is_(True))
    if filters.get("mine") and filters.get("user_id"):
        stmt = stmt.where(
            or_(Ticket.assignee_id == int(filters["user_id"]), Ticket.created_by == int(filters["user_id"]))
        )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    column = Ticket.created_at
    desc = True
    if sort:
        raw = sort.lstrip("-")
        desc = not sort.startswith("-")
        column = getattr(Ticket, raw, Ticket.created_at)
    stmt = stmt.order_by(column.desc() if desc else column.asc(), Ticket.id.desc())
    rows = db.execute(stmt.offset(offset).limit(limit)).scalars().all()
    return list(rows), total
