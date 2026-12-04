"""工单号 / 追踪号生成。"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# 同一进程内的并发建单在这里排队；跨进程/跨容器的那一半靠 SELECT ... FOR UPDATE。
# 只加进程锁是不够的（backend 可多副本），只加行锁也不够（SQLite 没有 FOR UPDATE）。
_SEQ_LOCK = threading.Lock()

# SQLite 没有行锁，而「读了未提交的行」看不到别的线程刚写的值 ——
# 光靠锁会把两个线程都读到的旧值发给它们（压测里就是这么撞号的）。
# 因此在无行锁的方言上再记一份进程内高水位：DB 行负责重启后不回头，内存水位负责同进程不撞号。
_SEQ_HIGH: dict[str, int] = {}

_LOCKING_DIALECTS = ("mysql", "mariadb", "postgresql", "oracle")


def new_trace_id() -> str:
    return uuid.uuid4().hex


def _bump_watermark_from_history(db: Session, prefix: str, day: str) -> int:
    """从历史数据里恢复当日序号水位。

    只按 tickets 表计数是不够的：工单被删除后重新建单会拿到同一个号，
    而 processed_events 里的幂等键（工单号+事件类型）不会随工单删除，
    于是新工单的事件会被当成重复消费直接丢弃 —— AI 永远不分析。
    因此这里把「已存在工单的最大序号」与「已消费幂等键里的最大序号」取最大值。
    """
    from common.models import ProcessedEvent, Ticket

    like = f"{prefix}{day}%"
    tail = len(prefix) + len(day)
    seq = 0

    max_no = db.scalar(select(func.max(Ticket.ticket_no)).where(Ticket.ticket_no.like(like)))
    if max_no:
        try:
            seq = max(seq, int(max_no[tail:]))
        except ValueError:
            pass

    keys = db.scalars(
        select(ProcessedEvent.idempotency_key).where(ProcessedEvent.idempotency_key.like(like))
    ).all()
    for key in keys:
        head = str(key).split(":")[0]
        try:
            seq = max(seq, int(head[tail:]))
        except (ValueError, IndexError):
            continue
    return seq


def _dialect_name(db: Session) -> str:
    try:
        return db.get_bind().dialect.name
    except Exception:  # pragma: no cover - 取不到就当不支持行锁
        return ""


def next_ticket_no(db: Session, prefix: str = "WO") -> str:
    """WO + yyyymmdd + 4 位日序号。

    序号来自 SystemSetting 里的持久计数器（键 `ticket_seq:WO<yyyymmdd>`），
    首次使用时用 `_bump_watermark_from_history` 抬高水位，保证删除工单不会导致重号。

    并发安全（这是压测抓到的真 bug：20 并发建单 3.27% 报
    `Duplicate entry 'WO202611270117' for key 'tickets.ix_tickets_ticket_no'`）：
    读-改-写必须串行，否则两个事务都读到 116 并各自写 117。
    这里用三层保险 —— 进程内锁 + 行级锁（MySQL/PG）+ 首次建行的 SAVEPOINT 重试。
    """
    from common.models import SystemSetting

    day = datetime.now().strftime("%Y%m%d")
    key = f"ticket_seq:{prefix}{day}"

    with _SEQ_LOCK:
        locking = _dialect_name(db) in _LOCKING_DIALECTS
        stmt = select(SystemSetting).where(SystemSetting.key == key)
        if locking:
            stmt = stmt.with_for_update()
        row = db.scalar(stmt)

        if row is None:
            # 两个进程同时走到这里时，后到的 INSERT 会撞主键；用 SAVEPOINT 兜住，
            # 失败只回滚这一小段，不拖垮调用方事务里已经排好的其它写入。
            seed = _bump_watermark_from_history(db, prefix, day)
            try:
                with db.begin_nested():
                    db.add(SystemSetting(key=key, value={"n": seed}))
                row = db.scalar(stmt)
            except IntegrityError:
                row = db.scalar(stmt)
            if row is None:  # pragma: no cover - 极端兜底
                raise RuntimeError(f"工单号计数器初始化失败：{key}")

        stored = int((row.value or {}).get("n", 0))
        if locking:
            seq = stored + 1
        else:
            # 无行锁：把进程内水位也算进来，避免读到别的线程尚未提交的旧值
            seq = max(stored, _SEQ_HIGH.get(key, 0)) + 1
            _SEQ_HIGH[key] = seq
        row.value = {"n": seq}
        db.flush()
        return f"{prefix}{day}{seq:04d}"
