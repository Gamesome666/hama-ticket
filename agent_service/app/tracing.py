"""Langfuse v4 适配层：默认全 no-op，任何异常都不外溢。

设计约束（按重要性排序）：
1. 关闭时零副作用：`get_tracer()` 只在 settings 明确开启且密钥齐全时才 `import langfuse`，
   因此默认路径连 opentelemetry 都不会加载。
2. 绝不抛异常：import 失败 / 初始化失败 / span 开启失败 / update 失败，一律降级为
   no-op，并只记 debug 日志。
3. 不在 import 时连网：本模块 module-level 只定义类与 ContextVar，客户端懒建。
4. span 生命周期必须由 `Tracer.span()` 托管（内部手动 `__enter__` / `__exit__`），
   保证 SDK 的异常永远不改变调用方的控制流——业务代码里抛出的异常照旧向上传播。

实测的 langfuse 4.15.4 API（**不是** v3 的 `start_as_current_span`）：
    Langfuse(public_key=..., secret_key=..., base_url=..., tracing_enabled=...)
    client.start_as_current_observation(name=..., as_type="agent"|"generation"|"tool"|"span",
                                        input=, output=, metadata=, level=, status_message=,
                                        model=, usage_details=)
    client.update_current_span(...) / client.update_current_generation(...)
    client.flush() / client.shutdown()
    langfuse 4.15.4 上 `start_as_current_span`、`start_as_current_generation`
    这两个方法**不存在**（hasattr 为 False，见 2026-11-26 实测）。
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional

from common.config import settings

log = logging.getLogger("hm.tracing")

# 请求级元数据（trace_id / ticket_no / chain / run_id）。
# 由 runtime / agents 在进入一次分析时 bind 一次即可；未 bind 时为空 dict，
# harness 仍然能出 span，只是 metadata 少几个字段。
_TRACE_META: ContextVar[Dict[str, Any]] = ContextVar("hm_trace_meta", default={})


class _NullSpan:
    """no-op span：与 Langfuse 观测对象的 `update()` 同形，调用即丢。"""

    __slots__ = ()

    def update(self, **fields: Any) -> "_NullSpan":
        return self

    def end(self) -> "_NullSpan":
        return self


_NULL_SPAN = _NullSpan()


def _clean(fields: Dict[str, Any]) -> Dict[str, Any]:
    """丢掉 None，避免把空值写进 span 属性。"""
    return {k: v for k, v in fields.items() if v is not None}


def brief(value: Any, limit: int = 200) -> str:
    """把任意入参转成不超过 limit 字的摘要（用于 span 的 input/output）。"""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            text = repr(value)
    return text[:limit]


class Tracer:
    """轻量 tracer。`enabled=False` 时所有方法都是空操作。"""

    __slots__ = ("_client", "enabled", "reason")

    def __init__(self, client: Any = None, reason: str = "disabled") -> None:
        self._client = client
        self.enabled = client is not None
        self.reason = reason  # disabled / missing-keys / import-failed:* / init-failed:* / ok

    # ------------------------------------------------------------------ #
    @contextmanager
    def span(self, name: str, kind: str = "span", **fields: Any) -> Iterator[Any]:
        """打开一个 span 上下文。关闭时 yield `_NullSpan`，无任何副作用。"""
        handle: Any = _NULL_SPAN
        cm: Any = None
        if self._client is not None:
            try:
                cm = self._client.start_as_current_observation(
                    name=name, as_type=kind, **_clean(fields)
                )
                handle = cm.__enter__()
            except Exception as exc:  # SDK 出问题不能影响业务
                log.debug("langfuse span 开启失败，降级 no-op：%s", exc)
                cm, handle = None, _NULL_SPAN
        try:
            yield handle
        finally:
            if cm is not None:
                try:
                    cm.__exit__(None, None, None)
                except Exception as exc:  # 收尾失败同样吞掉
                    log.debug("langfuse span 收尾失败：%s", exc)

    def update(self, span: Any, **fields: Any) -> Any:
        """更新 span 属性；no-op / 失败时都不抛。"""
        if self._client is None or span is None:
            return span
        fn = getattr(span, "update", None)
        if fn is None:
            return span
        try:
            fn(**_clean(fields))
        except Exception as exc:
            log.debug("langfuse span 更新失败：%s", exc)
        return span

    def flush(self) -> None:
        """把缓冲的 span 刷出去（进程退出前可调）。失败不抛。"""
        if self._client is None:
            return
        try:
            self._client.flush()
        except Exception as exc:
            log.debug("langfuse flush 失败：%s", exc)


# ---------------------------------------------------------------------- #
# 懒加载单例
# ---------------------------------------------------------------------- #
_TRACER: Optional[Tracer] = None


def _build_tracer() -> Tracer:
    """按 settings 决定是否真的接 Langfuse。全程不抛异常。"""
    if not getattr(settings, "langfuse_enabled", False):
        return Tracer(None, "disabled")

    public_key = (getattr(settings, "langfuse_public_key", "") or "").strip()
    secret_key = (getattr(settings, "langfuse_secret_key", "") or "").strip()
    if not (public_key and secret_key):
        # 有开关没密钥：明确退化，避免 SDK 打印 Authentication error
        log.warning("langfuse_enabled=true 但缺少 public/secret key，按 no-op 处理")
        return Tracer(None, "missing-keys")

    try:
        from langfuse import Langfuse  # 只有真要开启时才 import
    except Exception as exc:
        log.warning("langfuse 导入失败，可观测降级为 no-op：%s", exc)
        return Tracer(None, f"import-failed:{type(exc).__name__}")

    try:
        client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=(getattr(settings, "langfuse_host", "") or None),
            tracing_enabled=True,
        )
    except Exception as exc:
        log.warning("langfuse 初始化失败，可观测降级为 no-op：%s", exc)
        return Tracer(None, f"init-failed:{type(exc).__name__}")

    log.info("Langfuse 已启用，host=%s", getattr(settings, "langfuse_host", ""))
    return Tracer(client, "ok")


def get_tracer() -> Tracer:
    """取进程级 tracer（首次调用时构建）。永不抛异常。"""
    global _TRACER
    if _TRACER is None:
        try:
            _TRACER = _build_tracer()
        except Exception as exc:  # 兜底：连构建都不能炸
            log.warning("tracer 构建异常，按 no-op 处理：%s", exc)
            _TRACER = Tracer(None, f"build-failed:{type(exc).__name__}")
    return _TRACER


def reset_tracer() -> None:
    """丢掉缓存（测试 / 切换配置后使用）。"""
    global _TRACER
    _TRACER = None


# ---------------------------------------------------------------------- #
# 请求级元数据
# ---------------------------------------------------------------------- #
@contextmanager
def bind_trace_meta(**fields: Any) -> Iterator[Dict[str, Any]]:
    """在 with 块内绑定 trace_id / ticket_no / chain / run_id 等元数据。

    用法（runtime / agents 侧一行即可，不需要改 harness）：
        with bind_trace_meta(trace_id=ctx.trace_id, ticket_no=..., chain=ctx.chain, run_id=ctx.run_id):
            ...
    """
    merged = {**_TRACE_META.get(), **{k: v for k, v in fields.items() if v is not None}}
    token = _TRACE_META.set(merged)
    try:
        yield merged
    finally:
        _TRACE_META.reset(token)


def current_trace_meta() -> Dict[str, Any]:
    """当前上下文里的元数据副本（无绑定则为空 dict）。"""
    try:
        return dict(_TRACE_META.get())
    except Exception:  # 理论上不会发生；保险
        return {}


__all__ = [
    "Tracer",
    "get_tracer",
    "reset_tracer",
    "bind_trace_meta",
    "current_trace_meta",
    "brief",
]
