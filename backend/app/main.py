"""FastAPI 应用入口：四层架构中的「业务应用层」服务。

启动顺序：
1. init_db（建表）+ 幂等种子数据
2. 构建事件总线（Memory / Kafka）
3. 订阅 Agent 链路（embedded 时进程内拉起，独立部署时由 agent 容器消费）
4. 启动 Outbox 派发器（工单变更 → Kafka/Disk → Agent）
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, List

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from common.config import settings
from common.db import get_session_factory, init_db
from backend.app.services.bus import get_bus
from backend.app.services.event_outbox import OutboxDispatcher

logging.basicConfig(
    level=logging.INFO if not settings.debug else logging.DEBUG,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("hm.main")

# 路由模块清单：每个模块暴露 `router`（APIRouter），前缀自持
ROUTER_MODULES: List[str] = [
    "backend.app.api.routers.health",
    "backend.app.api.routers.auth",
    "backend.app.api.routers.users",
    "backend.app.api.routers.tickets",
    "backend.app.api.routers.duty",
    "backend.app.api.routers.routing",
    "backend.app.api.routers.ai",
    "backend.app.api.routers.ontology",
    "backend.app.api.routers.skills",
    "backend.app.api.routers.dashboard",
    "backend.app.api.routers.knowledge",
]

STATE: Dict[str, Any] = {"missing_routers": [], "started_at": time.time()}


def _include_routers(app: FastAPI) -> List[str]:
    missing: List[str] = []
    for mod in ROUTER_MODULES:
        try:
            module = importlib.import_module(mod)
            app.include_router(module.router)
        except ModuleNotFoundError as exc:
            # 并行开发期允许缺模块；HM_ENV=prod 时启动失败，避免带病上线
            if settings.env == "prod":
                raise
            log.warning("路由模块缺失 %s（%s）", mod, exc)
            missing.append(mod)
    return missing


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        cost = (time.perf_counter() - started) * 1000
        response.headers["X-Response-Time-ms"] = f"{cost:.1f}"
        if cost > 2000:
            log.warning("慢请求 %s %s %.0fms", request.method, request.url.path, cost)
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if settings.seed_on_start:
        from backend.app.db.seed import ensure_seed

        ensure_seed()

    bus = get_bus()
    bus.bind_loop(asyncio.get_running_loop())

    agent_runtime = None
    if settings.agent_embedded:
        from agent_service.app.runtime import get_runtime

        agent_runtime = get_runtime()
        agent_runtime.attach(bus)
        await agent_runtime.start()
        log.info("Agent 链路已内嵌启动（5 Agent + 1 回流消费者）")

    await bus.start()

    dispatcher = OutboxDispatcher(bus, get_session_factory())
    dispatcher.start()

    app.state.bus = bus
    app.state.dispatcher = dispatcher
    app.state.agent_runtime = agent_runtime

    log.info("%s 启动完成 env=%s db=%s bus=%s", settings.app_name, settings.env,
             "sqlite" if settings.sqlite else "mysql", type(bus).__name__)
    try:
        yield
    finally:
        await dispatcher.stop()
        if agent_runtime is not None:
            await agent_runtime.stop()
        await bus.stop()
        log.info("已优雅退出")


def create_app() -> FastAPI:
    app = FastAPI(
        title="HM 智能工单引擎",
        description="事件驱动 + 多 Agent 编排 + RAG 混合检索 + GraphRAG + Agent Harness 的工单智能化流水线",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if settings.cors_origins == "*" else settings.cors_origins.split(","),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestContextMiddleware)
    STATE["missing_routers"] = _include_routers(app)
    app.state.missing_routers = STATE["missing_routers"]

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):  # pragma: no cover
        log.exception("未处理异常 %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": f"服务内部错误：{exc}"})

    if settings.serve_frontend and (settings.frontend_dist and __import__("os").path.isdir(settings.frontend_dist)):
        app.mount("/", StaticFiles(directory=settings.frontend_dist, html=True), name="web")

    return app


app = create_app()
