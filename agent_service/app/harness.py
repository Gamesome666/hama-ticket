"""Agent Harness：模型决定调哪个工具，Harness 控制轮数、超时、降级。

工具箱（文章里点名的 5 个）：向量检索 / 图谱查询 / 工单查询 / 技能加载 / 转人工。
任何一步失败都不抛给业务侧：超轮数、超时、LLM 不可用 → 走 fallback 的确定性逻辑，
并在 trace 里留下 `degraded` 原因，前端 AI 卡片会显示「降级」而不是空白。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from agent_service.app.tracing import brief, current_trace_meta, get_tracer
from common.config import settings
from common.llm import LLMResult, extract_json, get_llm

log = logging.getLogger("hm.harness")


def _call_name(call: Any) -> str:
    """从 OpenAI 风格的 tool_call 里取函数名。"""
    fn = (call.get("function") or {}) if isinstance(call, dict) else {}
    return fn.get("name", "")


@dataclass
class Tool:
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: Union[Callable[[Dict[str, Any]], Any], Callable[[Dict[str, Any]], Awaitable[Any]]]

    def schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


@dataclass
class HarnessResult:
    data: Dict[str, Any] = field(default_factory=dict)
    text: str = ""
    mode: str = "heuristic"  # live | heuristic
    tokens: int = 0
    rounds: int = 0
    tool_calls: int = 0
    degraded: bool = False
    degrade_reason: str = ""
    steps: List[Dict[str, Any]] = field(default_factory=list)

    def trace(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "rounds": self.rounds,
            "tool_calls": self.tool_calls,
            "tokens": self.tokens,
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "steps": self.steps,
        }


class AgentHarness:
    def __init__(
        self,
        agent: str,
        system: str,
        tools: Optional[List[Tool]] = None,
        max_rounds: Optional[int] = None,
        timeout: Optional[float] = None,
        temperature: float = 0.15,
    ) -> None:
        self.agent = agent
        self.system = system
        self.tools = tools or []
        self.max_rounds = max_rounds or settings.agent_max_rounds
        self.timeout = timeout or settings.agent_timeout_seconds
        self.temperature = temperature
        self._by_name = {t.name: t for t in self.tools}

    # ------------------------------------------------------------------ #
    async def _call_tool(self, name: str, args: Dict[str, Any]) -> Any:
        tool = self._by_name.get(name)
        if tool is None:
            return {"error": f"unknown tool: {name}"}
        try:
            if asyncio.iscoroutinefunction(tool.handler):
                return await tool.handler(args)
            return await asyncio.to_thread(tool.handler, args)  # 同步工具（DB 查询）不阻塞事件循环
        except Exception as exc:  # 工具异常必须被吸收，Harness 负责兜底
            log.warning("工具 %s 执行失败：%s", name, exc)
            return {"error": str(exc)}

    async def run(
        self,
        task: str,
        fallback: Optional[Callable[[], Dict[str, Any]]] = None,
        fallback_reason: str = "llm-unavailable",
        meta: Optional[Dict[str, Any]] = None,
    ) -> HarnessResult:
        """跑一轮 Agent。外层套一个 agent span（Langfuse 关闭时是纯 no-op）。"""
        tracer = get_tracer()
        span_meta: Dict[str, Any] = {"agent": self.agent, "stage": self.agent}
        span_meta.update(current_trace_meta())
        if meta:
            span_meta.update({k: v for k, v in meta.items() if v is not None})

        with tracer.span(
            f"agent.{self.agent}",
            kind="agent",
            input={"task": (task or "")[:500]},
            metadata=dict(span_meta),
        ) as span:
            result = await self._run(task, fallback, fallback_reason)
            data = result.data if isinstance(result.data, dict) else {}
            tracer.update(
                span,
                output={
                    "confidence": data.get("confidence"),
                    "mode": result.mode,
                    "degraded": result.degraded,
                    "rounds": result.rounds,
                    "tool_calls": result.tool_calls,
                    "tokens": result.tokens,
                },
                metadata={**span_meta, "mode": result.mode},
                level="WARNING" if result.degraded else None,
                status_message=result.degrade_reason or None,
            )
            return result

    # ------------------------------------------------------------------ #
    async def _run(
        self,
        task: str,
        fallback: Optional[Callable[[], Dict[str, Any]]],
        fallback_reason: str,
    ) -> HarnessResult:
        llm = get_llm()
        result = HarnessResult()
        if not llm.available:
            return self._degrade(result, fallback, fallback_reason)

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": self.system},
            {"role": "user", "content": task},
        ]
        started = time.perf_counter()
        try:
            return await asyncio.wait_for(self._loop(messages, result), timeout=self.timeout)
        except asyncio.TimeoutError:
            log.warning("Agent %s 超时 %.1fs，降级", self.agent, self.timeout)
            result.steps.append({"type": "timeout", "at_ms": int(self.timeout * 1000)})
            return self._degrade(result, fallback, "timeout")
        except Exception as exc:  # 任何异常都降级，不影响工单主链路
            log.warning("Agent %s 异常，降级：%s", self.agent, exc)
            result.steps.append({"type": "error", "message": str(exc)[:300]})
            return self._degrade(result, fallback, f"error:{type(exc).__name__}")
        finally:
            result.steps.append({"type": "elapsed_ms", "value": int((time.perf_counter() - started) * 1000)})

    # ------------------------------------------------------------------ #
    async def _loop(self, messages: List[Dict[str, Any]], result: HarnessResult) -> HarnessResult:
        llm = get_llm()
        schemas = [t.schema() for t in self.tools]
        tracer = get_tracer()
        for round_no in range(1, self.max_rounds + 1):
            result.rounds = round_no
            prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
            with tracer.span(
                f"round.{round_no}",
                kind="generation",
                metadata={"agent": self.agent, "round": round_no, "prompt_chars": prompt_chars},
            ) as gen:
                call_started = time.perf_counter()
                res: LLMResult = await asyncio.to_thread(
                    llm.chat,
                    messages,
                    tools=schemas or None,
                    temperature=self.temperature,
                    max_tokens=1600,
                )
                elapsed_ms = int((time.perf_counter() - call_started) * 1000)
                result.tokens += res.tokens
                result.steps.append(
                    {
                        "type": "model",
                        "round": round_no,
                        "ms": elapsed_ms,
                        "tokens": res.tokens,
                        "mode": res.mode,
                    }
                )
                tracer.update(
                    gen,
                    model=res.model or None,
                    output=(res.text or "")[:200],
                    metadata={
                        "agent": self.agent,
                        "round": round_no,
                        "prompt_chars": prompt_chars,
                        "latency_ms": elapsed_ms,
                        "tokens": res.tokens,
                        "tool_calls": [_call_name(c) for c in (res.tool_calls or [])],
                        "llm_mode": res.mode,
                        "degraded": res.mode != "live",
                    },
                    # LLMResult 只有总 token，没有 input/output 拆分
                    usage_details={"total": res.tokens} if res.tokens else None,
                )
            if res.mode != "live":
                return self._degrade(result, None, res.error or "llm-failed")

            if res.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": res.text or "",
                        "tool_calls": res.tool_calls,
                    }
                )
                for call in res.tool_calls:
                    fn = (call.get("function") or {}) if isinstance(call, dict) else {}
                    name = fn.get("name", "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        args = {}
                    with tracer.span(
                        f"tool.{name or 'unknown'}",
                        kind="tool",
                        input={"args": brief(args)},
                        metadata={"agent": self.agent, "round": round_no, "tool": name},
                    ) as tool_span:
                        tool_started = time.perf_counter()
                        output = await self._call_tool(name, args)
                        tool_ms = int((time.perf_counter() - tool_started) * 1000)
                        result.tool_calls += 1
                        ok = not (isinstance(output, dict) and "error" in output)
                        result.steps.append(
                            {
                                "type": "tool",
                                "name": name,
                                "args": args,
                                "ok": ok,
                                "ms": tool_ms,
                            }
                        )
                        payload = json.dumps(output, ensure_ascii=False)
                        tracer.update(
                            tool_span,
                            output={"result_chars": len(payload), "ok": ok},
                            metadata={
                                "agent": self.agent,
                                "round": round_no,
                                "tool": name,
                                "ok": ok,
                                "latency_ms": tool_ms,
                            },
                            level=None if ok else "WARNING",
                            status_message=None if ok else str(output.get("error"))[:200],
                        )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id", f"call_{result.tool_calls}"),
                            "name": name,
                            "content": payload[:4000],
                        }
                    )
                continue

            data = extract_json(res.text) or {}
            if not data:
                data = {"summary": (res.text or "").strip()[:2000]}
            result.data = data
            result.text = res.text or ""
            result.mode = "live"
            result.degraded = False
            return result

        # 轮数用尽：最后一次输出若可解析就用，否则降级
        if result.data:
            return result
        return self._degrade(result, None, "max-rounds")

    def _degrade(
        self,
        result: HarnessResult,
        fallback: Optional[Callable[[], Dict[str, Any]]],
        reason: str,
    ) -> HarnessResult:
        result.mode = "heuristic"
        result.degraded = True
        result.degrade_reason = reason
        if fallback is not None:
            try:
                result.data = fallback() or {}
            except Exception as exc:
                log.warning("Agent %s 降级逻辑失败：%s", self.agent, exc)
                result.data = {}
                result.degrade_reason = f"{reason}+fallback-error:{type(exc).__name__}"
        result.steps.append({"type": "fallback", "reason": result.degrade_reason})
        return result
