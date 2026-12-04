"""pytest 全局装配：独立测试库 + 内存事件总线 + mock LLM。

注意：所有环境变量必须在 import common.config 之前设置（settings 是模块级单例）。
"""
from __future__ import annotations

import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_DB = ROOT / "data" / "test_hm.db"
TEST_DB.parent.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("HM_ENV", "test")
os.environ["HM_DATABASE_URL"] = f"sqlite:///{TEST_DB.as_posix()}"
os.environ["HM_AGENT_EMBEDDED"] = "false"
os.environ["HM_LLM_MODE"] = "mock"
os.environ["HM_SEED_ON_START"] = "false"
os.environ["HM_KAFKA_BOOTSTRAP"] = ""
os.environ["HM_REDIS_URL"] = ""
os.environ["HM_NEO4J_URI"] = ""
os.environ["HM_MILVUS_URI"] = ""
os.environ["HM_LANGFUSE_ENABLED"] = "false"
# 测试永远用确定性 hash 向量：不加载 sentence-transformers 模型（.env 里可能已切真模型）
os.environ["HM_EMBEDDING_PROVIDER"] = "hash"
# 精排默认走纯加权，避免测试依赖 CrossEncoder 模型文件
os.environ["HM_RERANK_PROVIDER"] = "weighted"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def prepared_db():
    """建库 + 种子（一次）。"""
    from common.db import init_db
    from backend.app.db.seed import ensure_seed

    for suffix in ("", "-wal", "-shm"):
        p = pathlib.Path(str(TEST_DB) + suffix)
        if p.exists():
            p.unlink()
    init_db()
    ensure_seed(force=True)
    yield


@pytest.fixture(scope="session")
def app(prepared_db):
    from backend.app.main import app as fastapi_app

    return fastapi_app


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def db_session(app):
    from common.db import get_session_factory

    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()


def _login(client: TestClient, username: str, password: str) -> dict:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def admin_headers(client):
    return _login(client, "admin", "admin123")


@pytest.fixture()
def ops_headers(client):
    return _login(client, "co01", "co123456")


@pytest.fixture()
def cs_headers(client):
    return _login(client, "cs01", "cs123456")


@pytest.fixture()
def dev_headers(client):
    return _login(client, "dev01", "dev123456")


@pytest.fixture()
def login_as(client):
    def _f(username: str, password: str) -> dict:
        return _login(client, username, password)

    return _f


@pytest.fixture()
async def agent_runtime():
    """独立的 Agent 运行时（MemoryBus 就地跑，不依赖 Kafka/Redis）。"""
    from backend.app.services.bus import MemoryBus, set_bus
    from agent_service.app.idempotency import get_idempotency
    from agent_service.app.runtime import get_runtime

    bus = MemoryBus(workers_per_topic=2)
    set_bus(bus)
    runtime = get_runtime()
    runtime.attach(bus)
    runtime._started = False
    runtime.events_handled = 0
    runtime.events_dropped = 0
    runtime.duplicates = 0
    runtime.failed = 0
    runtime.last_error = ""
    for stat in runtime._stats.values():
        stat.update({"processed": 0, "failed": 0, "total_ms": 0, "last_at": None, "last_ticket": ""})
    get_idempotency().hits = 0
    get_idempotency().misses = 0
    await runtime.start()
    try:
        yield runtime
    finally:
        await runtime.stop()
        set_bus(None)
