"""后端 ↔ Agent 服务的桥接。

embedded 模式：直接读进程内 Runtime 状态；
独立容器模式：HTTP 调 Agent 服务的 /api/agent/status。
"""
from __future__ import annotations

import logging
from typing import Any, Dict

import httpx

from common.config import settings

log = logging.getLogger("hm.bridge")


def embedded() -> bool:
    return bool(settings.agent_embedded)


def _empty(reason: str) -> Dict[str, Any]:
    return {"available": False, "reason": reason, "agents": [], "queue": {}, "totals": {}}


def agent_status() -> Dict[str, Any]:
    if embedded():
        try:
            from agent_service.app.runtime import get_runtime

            return get_runtime().status()
        except Exception as exc:  # pragma: no cover - 启动期
            log.warning("读取内嵌 Agent 状态失败：%s", exc)
            return _empty(f"embedded-error: {exc}")
    try:
        with httpx.Client(timeout=3.0) as c:
            resp = c.get(settings.agent_api_url.rstrip("/") + "/api/agent/status")
            resp.raise_for_status()
            data = resp.json()
            data.setdefault("available", True)
            return data
    except Exception as exc:
        return _empty(f"agent-service-unreachable: {exc}")


def agent_health() -> Dict[str, Any]:
    if embedded():
        return {"mode": "embedded", "ok": True}
    try:
        with httpx.Client(timeout=2.0) as c:
            resp = c.get(settings.agent_api_url.rstrip("/") + "/healthz")
            return {"mode": "remote", "ok": resp.status_code == 200, "code": resp.status_code}
    except Exception as exc:
        return {"mode": "remote", "ok": False, "error": str(exc)}
