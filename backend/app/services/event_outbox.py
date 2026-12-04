"""事务性 Outbox + 派发器。

- 业务事务里 `enqueue_event()` 写 ticket_events（与工单变更同事务）；
- 后台 dispatcher 轮询 pending → 投递到 `hm.ticket.events` → 标记 sent；
- 至少一次投递，配合下游 Redis 幂等键（工单号+事件类型）实现「恰好一次」效果。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from common.events import TicketEvent, build_event, event_type_for, snapshot_from_orm
from common.models import Ticket, TicketEvent as TicketEventRow

log = logging.getLogger("hm.outbox")


def enqueue_event(
    db: Session,
    ticket: Ticket,
    before: Optional[Dict[str, Any]] = None,
    changed_fields: Optional[List[str]] = None,
    force_type: Optional[str] = None,
) -> TicketEventRow:
    """在业务事务内登记事件（尚未投递）。"""
    after_snap = snapshot_from_orm(ticket)
    before_snap = None
    if before is not None:
        from common.events import TicketSnapshot

        before_snap = TicketSnapshot(**before)
    etype = force_type or event_type_for(before_snap, after_snap)
    event: TicketEvent = build_event(
        etype, before_snap, after_snap, changed_fields or [], binlog_pos=ticket.version
    )
    row = TicketEventRow(
        event_id=event.event_id,
        event_type=event.event_type,
        ticket_id=ticket.id,
        ticket_no=ticket.ticket_no,
        payload=event.model_dump(mode="json"),
        idempotency_key=event.idempotency_key,
        status="pending",
    )
    db.add(row)
    return row


class OutboxDispatcher:
    """单实例轮询派发，保证同一工单的事件顺序。"""

    def __init__(self, bus, session_factory, interval: float = 0.4, batch: int = 50):
        self.bus = bus
        self.session_factory = session_factory
        self.interval = interval
        self.batch = batch
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()
        self.dispatched = 0

    async def run(self) -> None:
        log.info("outbox dispatcher started")
        while not self._stop.is_set():
            try:
                n = self.dispatch_once()
                if n:
                    log.debug("dispatched %d events", n)
            except Exception:
                log.exception("outbox dispatch loop error")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                continue
        log.info("outbox dispatcher stopped")

    def start(self) -> None:
        self._task = asyncio.create_task(self.run(), name="outbox-dispatcher")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await asyncio.gather(self._task, return_exceptions=True)

    def dispatch_once(self) -> int:
        from common.events import Topics as T

        db = self.session_factory()
        sent = 0
        try:
            rows = (
                db.execute(
                    select(TicketEventRow)
                    .where(TicketEventRow.status == "pending")
                    .order_by(TicketEventRow.id)
                    .limit(self.batch)
                )
                .scalars()
                .all()
            )
            for row in rows:
                try:
                    self.bus.publish_threadsafe(T.EVENTS, row.payload)
                    row.status = "sent"
                    row.sent_at = datetime.now()
                    sent += 1
                except Exception as exc:
                    row.attempts += 1
                    row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                    row.status = "failed" if row.attempts >= 5 else "pending"
                    log.warning("派发失败 event=%s: %s", row.event_id, exc)
            db.commit()
            self.dispatched += sent
        finally:
            db.close()
        return sent
