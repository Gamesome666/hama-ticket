"""方案回流消费者：唯一负责把 AI 结果写回工单的地方。

这样 Agent 只往 RESULT topic 投递，写库收敛到一个消费者——避免多个 Agent
并发改同一张工单，也让「页面立即返回、AI 后台接力」这条链路成立。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from common.db import session_scope
from common.models import AgentRun, AgentStep, OperationLog, Ticket
from common.ontology import name_of

log = logging.getLogger("hm.writeback")


def _now() -> datetime:
    """与 models 里 default=datetime.now 保持同一口径（naive 本地时间），避免算耗时为负。"""
    return datetime.now()


CONFIDENT_THRESHOLD = 0.6
_TEXT_KEYS = ("talk_track", "text", "content", "summary", "answer", "value")


def _text(value: Any) -> str:
    """把模型/Agent 产出的任意形状压成字符串。

    大模型偶尔会把字段再包一层（例如 talk_track 返回 {segments:[...], talk_track:"..."}），
    而 ai_talk_track / ai_summary 是 TEXT 列，直接塞 dict 会让 sqlite 绑定失败（整条回流丢失）。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in _TEXT_KEYS:
            if key in value:
                got = _text(value[key])
                if got:
                    return got
        segments = value.get("segments")
        if isinstance(segments, list):
            return "\n\n".join(part for part in (_text(s) for s in segments) if part)
        return ""
    if isinstance(value, (list, tuple)):
        return "\n\n".join(part for part in (_text(v) for v in value) if part)
    return str(value)


def _steps(value: Any) -> list:
    """方案步骤归一化成 [{step,action,owner}]；兼容 {"steps":[...]} 与纯字符串列表。"""
    if isinstance(value, dict):
        value = value.get("steps") or []
    if not isinstance(value, list):
        return []
    out = []
    for i, step in enumerate(value, start=1):
        if isinstance(step, dict):
            action = _text(step.get("action") or step.get("step") or step)
            out.append({"step": step.get("step") if isinstance(step.get("step"), int) else i, "action": action, "owner": _text(step.get("owner"))})
        else:
            out.append({"step": i, "action": _text(step), "owner": ""})
    return [s for s in out if s["action"]]


def _evidence(value: Any) -> list:
    if isinstance(value, dict):
        value = value.get("evidence") or []
    if not isinstance(value, list):
        return []
    return [e for e in value if isinstance(e, dict)][:8]



def apply_result(db: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """把一次完整链路的结果写到工单 AI 卡片字段。"""
    ticket_no = payload.get("ticket_no") or ""
    ticket = db.execute(select(Ticket).where(Ticket.ticket_no == ticket_no)).scalar_one_or_none()
    if ticket is None:
        log.warning("回流找不到工单：%s", ticket_no)
        return {"ok": False, "detail": "ticket-not-found"}

    classification = payload.get("classification") or {}
    extraction = payload.get("extraction") or {}
    recommendation = payload.get("recommendation") or {}
    talktrack = payload.get("talktrack") or {}
    verdict = payload.get("verdict") or {}

    ticket.ai_status = "done"
    ticket.ai_business_line = classification.get("business_line") or ticket.ai_business_line or ""
    ticket.ai_problem_type = classification.get("problem_type") or ticket.ai_problem_type or ""
    ticket.ai_confidence = float(recommendation.get("confidence") or classification.get("confidence") or 0.0)
    ticket.ai_need_human = bool(
        classification.get("needs_human") or recommendation.get("needs_human") or verdict.get("resolved") is False
    )
    ticket.ai_summary = _text(recommendation.get("summary"))
    ticket.ai_solution = _steps(recommendation.get("steps") or recommendation.get("solution"))
    ticket.ai_evidence = _evidence(recommendation.get("evidence"))
    ticket.ai_talk_track = _text(talktrack.get("talk_track") if "talk_track" in talktrack else talktrack)
    if verdict.get("resolved") is not None:
        # ai_verdict 是 String 列：存归一化 code（兼容旧布尔值靠读取侧 verdict_code 归一化）
        ticket.ai_verdict = "resolved" if verdict["resolved"] else "unresolved"
    ticket.ai_trace_id = payload.get("trace_id") or ticket.ai_trace_id
    ticket.ai_chain = payload.get("chain") or ticket.ai_chain or "recommend"
    ticket.ai_model = (
        payload.get("model")
        or (recommendation.get("mode") or classification.get("mode") or "")
        or ticket.ai_model
        or ""
    )
    ticket.ai_tokens = int(payload.get("tokens") or 0)
    ticket.ai_latency_ms = int(payload.get("latency_ms") or 0)
    ticket.ai_updated_at = _now()

    if not ticket.business_line or ticket.business_line == "unknown":
        ticket.business_line = ticket.ai_business_line
    if not ticket.problem_type or ticket.problem_type == "unknown":
        ticket.problem_type = ticket.ai_problem_type
    if not ticket.app_version and extraction.get("app_version"):
        ticket.app_version = extraction["app_version"]
    if not ticket.device_model and extraction.get("device_model"):
        ticket.device_model = extraction["device_model"]

    # 待处理 → 待确认：客服看得到 AI 结论，但采纳仍需人点
    if ticket.status == "pending":
        ticket.status = "pending_confirm"

    summary = recommendation.get("summary") or "AI 已完成分析"
    db.add(
        OperationLog(
            ticket_id=ticket.id,
            ticket_no=ticket.ticket_no,
            actor_id=None,
            actor_name="agent:writeback",
            action="ai_analyzed",
            detail=(
                f"AI 完成分析：{name_of(ticket.ai_business_line) or ticket.ai_business_line}/"
                f"{name_of(ticket.ai_problem_type) or ticket.ai_problem_type}，置信度 {ticket.ai_confidence:.2f}；{summary}"
            )[:900],
            meta={
                "trace_id": ticket.ai_trace_id,
                "needs_human": ticket.ai_need_human,
                "chain": payload.get("chain"),
                "evidence": len(ticket.ai_evidence or []),
            },
        )
    )

    run_id = payload.get("run_id")
    run = db.get(AgentRun, int(run_id)) if run_id else None
    step_id = None
    if run is not None:
        # 回流消费者本身也是链路的一环（文章里的「1 个方案回流消费者」），
        # 记一条 AgentStep，大屏与轨迹里才看得到它到底消费了多少单。
        step = AgentStep(
            run_id=run.id,
            agent="writeback",
            status="success",
            input_summary=f"{ticket.ticket_no} ai_status={ticket.ai_status} chain={payload.get('chain') or 'recommend'}",
            output={
                "ai_status": ticket.ai_status,
                "confidence": ticket.ai_confidence,
                "needs_human": ticket.ai_need_human,
                "evidence": len(ticket.ai_evidence or []),
            },
            model=ticket.ai_model or "",
            tokens=0,
            latency_ms=int(payload.get("writeback_latency_ms") or 0),
        )
        db.add(step)
        db.flush()
        step_id = step.id
        run.status = "success"
        run.current_agent = "writeback"
        run.finished_at = _now()
        if run.created_at:
            run.latency_ms = int(max((run.finished_at - run.created_at).total_seconds(), 0) * 1000)
        run.tokens = max(run.tokens, int(payload.get("tokens") or 0))
        run.steps_count = max(run.steps_count, 0) + 1

    db.commit()
    return {
        "ok": True,
        "ticket_no": ticket.ticket_no,
        "ai_status": ticket.ai_status,
        "needs_human": ticket.ai_need_human,
        "confidence": ticket.ai_confidence,
        "step_id": step_id,
    }


class WritebackConsumer:
    """独立消费 RESULT topic（对应文章里的「方案回流消费者」）。"""

    name = "writeback"

    def __init__(self) -> None:
        self.handled = 0
        self.failed = 0

    async def handle(self, message: Dict[str, Any]) -> None:
        payload = message.get("payload") or {}
        started = time.perf_counter()
        try:
            with session_scope() as db:
                result = apply_result(db, payload)
            # 回流耗时必须等 commit 之后才准（含落库开销），补写回那条 step
            elapsed = int((time.perf_counter() - started) * 1000)
            if result.get("step_id"):
                with session_scope() as db:
                    step = db.get(AgentStep, result["step_id"])
                    if step is not None:
                        step.latency_ms = max(elapsed, 0)
            self.handled += 1
            log.info("AI 结果已回流 %s → %s", payload.get("ticket_no"), result.get("ai_status"))
        except Exception as exc:
            self.failed += 1
            log.exception("回流失败 %s：%s", payload.get("ticket_no"), exc)

    def stats(self) -> dict:
        return {"handled": self.handled, "failed": self.failed}


