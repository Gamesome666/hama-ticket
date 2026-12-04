"""工单处理 Agent 服务（独立容器入口）。

与后端服务完全解耦：后端只负责发事件，Agent 服务订阅 topic 干活、写完回流。
本地开发可以设置 HM_AGENT_EMBEDDED=true 把它挂进后端同一进程（默认）。
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import FastAPI
from pydantic import BaseModel

from common.config import get_settings
from common.db import init_db, session_scope

from .runtime import get_runtime

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("hm.agent.main")
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    from backend.app.services.bus import build_bus, set_bus

    init_db()
    bus = build_bus()
    set_bus(bus)
    runtime = get_runtime().attach(bus)
    await runtime.start()
    log.info("Agent 服务就绪，模式=%s", "embedded" if settings.agent_embedded else "standalone")
    try:
        yield
    finally:
        await runtime.stop()


app = FastAPI(title="HM 智能工单 · Agent 服务", version="1.0.0", lifespan=lifespan)


class TriggerIn(BaseModel):
    ticket_no: str
    chain: Optional[str] = None


@app.get("/healthz")
async def healthz() -> Dict[str, Any]:
    runtime = get_runtime()
    status = runtime.status()
    return {
        "ok": True,
        "service": "hm-agent",
        "started": status["started"],
        "agents": len(status["agents"]),
    }


@app.get("/api/agent/status")
async def agent_status() -> Dict[str, Any]:
    return get_runtime().status()


@app.post("/api/agent/trigger")
async def agent_trigger(body: TriggerIn) -> Dict[str, Any]:
    return await get_runtime().trigger(body.ticket_no, body.chain)


@app.get("/api/agent/chains")
async def agent_chains() -> Dict[str, Any]:
    runtime = get_runtime()
    return {"ok": True, "chains": runtime.status()["chains"]}


@app.get("/api/agent/skills")
async def agent_skills(stage: str = "recommend") -> Dict[str, Any]:
    from .skills import get_skill_registry

    registry = get_skill_registry()
    return {"ok": True, "stage": stage, "skills": registry.summaries(stage)}


@app.get("/api/agent/knowledge/stats")
async def agent_knowledge_stats() -> Dict[str, Any]:
    from common.models import KnowledgeChunk, KnowledgeDoc
    from sqlalchemy import func, select

    with session_scope() as db:
        docs = db.execute(select(func.count(KnowledgeDoc.id))).scalar() or 0
        chunks = db.execute(select(func.count(KnowledgeChunk.id))).scalar() or 0
    return {"ok": True, "docs": docs, "chunks": chunks}


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("agent_service.app.main:app", host="0.0.0.0", port=8100, reload=False)
