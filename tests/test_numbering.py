"""工单号生成：删除工单后不能重号（否则幂等键复用会吞掉新事件）。"""
from __future__ import annotations

from sqlalchemy import select

from common.ids import next_ticket_no
from common.models import ProcessedEvent, Ticket


def test_ticket_no_does_not_reuse_after_delete(db_session):
    first = db_session.scalar(select(Ticket.ticket_no).order_by(Ticket.id.desc()))
    a = next_ticket_no(db_session)
    assert a != first
    db_session.add(Ticket(ticket_no=a, title="编号测试 A", content="x"))
    db_session.flush()

    # 删除后按「计数」重新编号会撞号，编号器应基于持久水位
    db_session.query(Ticket).filter(Ticket.ticket_no == a).delete()
    db_session.flush()
    b = next_ticket_no(db_session)
    assert b != a

    # 幂等键水位：即使工单行被删，processed_events 里的历史键也要抬高序号
    db_session.add(ProcessedEvent(idempotency_key=f"{b}:ticket.created:1", stage="orchestrator", ticket_no=b))
    db_session.flush()
    db_session.query(Ticket).filter(Ticket.ticket_no == b).delete()
    db_session.flush()
    c = next_ticket_no(db_session)
    assert c not in {a, b}
    assert int(c[-4:]) > int(b[-4:])


def test_concurrent_numbering_is_unique(app):
    """并发建单不许撞号。

    压测（Locust 20 并发）抓到的真 bug：读-改-写计数器竞态 →
    两个事务都拿到同一个号 → `Duplicate entry 'WO…117' for key 'tickets.ix_tickets_ticket_no'` → 500。
    修复在 `common/ids.next_ticket_no`（进程锁 + FOR UPDATE + SAVEPOINT），这条测试钉住它。
    """
    from concurrent.futures import ThreadPoolExecutor

    from common.db import get_session_factory

    factory = get_session_factory()

    def create_one(_: int) -> str:
        db = factory()
        try:
            no = next_ticket_no(db)
            db.add(Ticket(ticket_no=no, title="并发编号", content="x"))
            db.commit()
            return no
        finally:
            db.close()

    # 单进程内 8 线程 × 2 批：既覆盖线程竞态，也不至于把 SQLite 写锁压爆
    with ThreadPoolExecutor(max_workers=8) as pool:
        numbers = list(pool.map(create_one, range(16)))

    assert len(numbers) == 16
    assert len(set(numbers)) == 16, f"出现重号：{sorted(numbers)}"
