"""数据库引擎与会话。SQLite 默认开启 WAL，保证 backend 与 agent_service 多进程可读。"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from functools import lru_cache
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from common.config import settings

log = logging.getLogger("hm.db")


class Base(DeclarativeBase):
    pass


def _build_engine(url: str) -> Engine:
    kwargs: dict = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    else:
        kwargs.update({"pool_size": 10, "max_overflow": 20, "pool_recycle": 1800})
    eng = create_engine(url, **kwargs)

    if url.startswith("sqlite"):

        @event.listens_for(eng, "connect")
        def _sqlite_pragma(dbapi_conn, _record):  # pragma: no cover - 驱动回调
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return eng


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return _build_engine(settings.database_url)


@lru_cache(maxsize=1)
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    db = get_session_factory()()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_db() -> Iterator[Session]:
    """FastAPI 依赖。"""
    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()


def _create_all_with_retry() -> None:
    """建表时对「数据库还没准备好」做退避重试。

    为什么必须重试：容器冷启动时 MySQL 可能已经通过 TCP 健康检查，但业务库
    还没接受连接；init_db() 直接抛 OperationalError 会让 uvicorn 启动失败退出，
    compose 重启容器后 Docker 会重新分配容器 IP，于是 nginx 缓存的上游地址失效，
    前端看到的就是 502。重试把这条故障链在第一环切断。
    """
    attempts = max(1, int(settings.db_init_retries))
    delay = max(0.1, float(settings.db_init_retry_delay_seconds))
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            Base.metadata.create_all(bind=get_engine())
            if attempt > 1:
                log.info("数据库在第 %d 次尝试后可用", attempt)
            return
        except OperationalError as exc:  # 连接被拒 / 库不存在
            last_error = exc
            if attempt >= attempts:
                break
            first_line = str(exc).splitlines()[0][:200]
            log.warning(
                "数据库未就绪（%d/%d）：%s；%.1fs 后重试",
                attempt, attempts, first_line, delay,
            )
            time.sleep(delay)
    raise last_error  # type: ignore[misc]


def init_db(create_all: bool = True) -> None:
    from common import models  # noqa: F401  触发模型注册

    if create_all:
        _create_all_with_retry()
