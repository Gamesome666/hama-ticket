"""演示库清理：删掉联调失败的残留工单（ai_status=queued/failed），保留成功的样本。"""
from __future__ import annotations

import sys

from sqlalchemy import delete, select

from common.db import session_scope
from common.models import (
    AIFeedback,
    AgentRun,
    AgentStep,
    OperationLog,
    ProcessedEvent,
    Ticket,
    TicketEvent,
)

BAD = ("queued", "processing", "failed")


def main(apply: bool = False) -> int:
    with session_scope() as db:
        rows = db.scalars(select(Ticket).where(Ticket.ai_status.in_(BAD))).all()
        print("待清理：", [(t.ticket_no, t.ai_status, t.created_at) for t in rows])
        if not rows:
            print("无需清理")
            return 0
        for t in rows:
            run_ids = db.scalars(select(AgentRun.id).where(AgentRun.ticket_id == t.id)).all()
            if run_ids:
                db.execute(delete(AgentStep).where(AgentStep.run_id.in_(run_ids)))
            db.execute(delete(AgentRun).where(AgentRun.ticket_id == t.id))
            db.execute(delete(AIFeedback).where(AIFeedback.ticket_id == t.id))
            db.execute(delete(OperationLog).where(OperationLog.ticket_id == t.id))
            db.execute(delete(TicketEvent).where(TicketEvent.ticket_id == t.id))
            db.execute(delete(ProcessedEvent).where(ProcessedEvent.ticket_no == t.ticket_no))
            db.execute(delete(Ticket).where(Ticket.id == t.id))
        if not apply:
            db.rollback()
            print("dry-run（加 --apply 才真正删除）")
            return 0
        print(f"已删除 {len(rows)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main(apply="--apply" in sys.argv))
