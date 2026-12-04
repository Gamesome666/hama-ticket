"""幂等：同一（工单号+事件类型+版本）只处理一次。

Redis 可用时走 `SET NX EX`，否则落 `processed_events` 表（唯一约束兜底）。
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.config import settings
from common.db import get_session_factory
from common.models import ProcessedEvent

log = logging.getLogger("hm.idempotency")

TTL_SECONDS = 7 * 24 * 3600


class IdempotencyStore:
    def __init__(self) -> None:
        self._redis = None
        self._redis_checked = False
        self.hits = 0
        self.misses = 0

    # ------------------------------------------------------------------ #
    def _client(self):
        if self._redis_checked:
            return self._redis
        self._redis_checked = True
        if not settings.redis_url:
            return None
        try:
            import redis  # 可选依赖

            self._redis = redis.Redis.from_url(settings.redis_url, decode_responses=True)
            self._redis.ping()
            log.info("幂等使用 Redis：%s", settings.redis_url)
        except Exception as exc:  # 连不上就退化为数据库
            log.warning("Redis 不可用，幂等退化为数据库：%s", exc)
            self._redis = None
        return self._redis

    # ------------------------------------------------------------------ #
    def acquire(self, key: str, stage: str = "entry", db: Optional[Session] = None) -> bool:
        """True = 首次处理；False = 重复消息，直接丢弃。"""
        client = self._client()
        if client is not None:
            try:
                ok = bool(client.set(f"hm:idem:{stage}:{key}", "1", nx=True, ex=TTL_SECONDS))
                if ok:
                    self.misses += 1
                else:
                    self.hits += 1
                return ok
            except Exception as exc:  # Redis 抖动 → 落库兜底
                log.warning("Redis 幂等失败，降级数据库：%s", exc)
        own = db is None
        session = db or get_session_factory()()
        try:
            # 表上只有 idempotency_key 唯一约束，故落库时把 stage 编进键，
            # 否则同一工单的 classify / recommend 两个阶段会互相顶掉。
            session.add(
                ProcessedEvent(idempotency_key=f"{stage}:{key}", stage=stage, ticket_no=key.split(":")[0])
            )
            session.commit()
            self.misses += 1
            return True
        except IntegrityError:
            session.rollback()
            self.hits += 1
            return False
        finally:
            if own:
                session.close()

    def release(self, key: str, stage: str = "entry") -> None:
        """处理失败时释放，允许重投。"""
        client = self._client()
        if client is not None:
            try:
                client.delete(f"hm:idem:{stage}:{key}")
            except Exception:
                pass
        session = get_session_factory()()
        try:
            row = session.execute(
                select(ProcessedEvent).where(ProcessedEvent.idempotency_key == f"{stage}:{key}")
            ).scalar_one_or_none()
            if row:
                session.delete(row)
                session.commit()
        finally:
            session.close()

    def stats(self) -> dict:
        return {
            "backend": "redis" if self._client() is not None else "database",
            "duplicates_dropped": self.hits,
            "first_seen": self.misses,
        }


_store: Optional[IdempotencyStore] = None


def get_idempotency() -> IdempotencyStore:
    global _store
    if _store is None:
        _store = IdempotencyStore()
    return _store
