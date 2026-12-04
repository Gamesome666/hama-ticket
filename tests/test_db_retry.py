"""回归：init_db 必须对「数据库尚未就绪」退避重试。

背景（真实故障）：容器冷启动时 MySQL 可能已通过 TCP 健康检查、但业务库还没接受连接。
旧实现里 init_db() 直接抛 OperationalError → uvicorn 启动失败退出 → compose 重启容器
→ Docker 重新分配容器 IP → nginx 缓存的上游地址失效 → 前端看到 502 Bad Gateway。
本测试锁住「第一次/第二次连接被拒仍会重试，最终成功」和「重试耗尽才抛出」两条行为。
"""
from __future__ import annotations

import pytest
from sqlalchemy.exc import OperationalError

import common.db as db


def _refused() -> OperationalError:
    return OperationalError(
        "SELECT 1",
        {},
        Exception('(2003, "Can\'t connect to MySQL server on \'mysql\' ([Errno 111] Connection refused)")'),
    )


def test_init_db_retries_until_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def fake_create_all(bind=None):  # noqa: ANN001, ANN202
        calls["n"] += 1
        if calls["n"] < 3:
            raise _refused()

    monkeypatch.setattr(db.Base.metadata, "create_all", fake_create_all)
    monkeypatch.setattr(db.settings, "db_init_retries", 5)
    monkeypatch.setattr(db.settings, "db_init_retry_delay_seconds", 0.0)

    db.init_db()

    assert calls["n"] == 3, "前两次连接被拒应重试，第三次成功后返回"


def test_init_db_gives_up_after_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    def always_refused(bind=None):  # noqa: ANN001, ANN202
        calls["n"] += 1
        raise _refused()

    monkeypatch.setattr(db.Base.metadata, "create_all", always_refused)
    monkeypatch.setattr(db.settings, "db_init_retries", 2)
    monkeypatch.setattr(db.settings, "db_init_retry_delay_seconds", 0.0)

    with pytest.raises(OperationalError):
        db.init_db()

    assert calls["n"] == 2, "重试次数必须收敛到 db_init_retries，不能无限重试"
