"""Agent 运行时：LangGraph 编排（默认）+ Topic 投递（可选）双执行模式。

设计要点（对应文章里的架构约束）：
1. 走哪条链路、下一跳是谁 —— 由图定义（`graph.GRAPH_SPEC`）的确定性条件边决定，
   不交给大模型；大模型只负责「读懂内容」：分类、抽取、推荐、话术、沉淀。
2. 两种执行模式由 `HM_ORCHESTRATOR` 控制：
   - `langgraph`（默认）：`handle_event` 内用编译好的 StateGraph 在进程内跑完整条链，
     Topic 只承载初始事件；节点复用同一套落库逻辑（AgentStep / token 累加 / 幂等）。
   - `topic`：保留旧路径——每个阶段独立订阅 topic、独立消费组、独立扩容，逐站 publish。
   两条路径共用同一份 `GRAPH_SPEC`，链路顺序不会漂移。
3. 结果统一收口在唯一的回流消费者（writeback）写回工单；langgraph 模式下它就是图的
   终点节点 `writeback`，不会再去 publish 下一站（否则双重执行）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from sqlalchemy import select

from common.config import get_settings
from common.db import session_scope
from common.events import Topics, snapshot_from_orm
from common.ids import new_trace_id
from common.models import AgentRun, AgentStep, Ticket
from common.ontology import name_of

from .agents import AgentContext, get_agent, judge_closure
from .graph import (
    GRAPH_SPEC,
    RECURSION_LIMIT,
    RESULT_STAGE,
    GraphState,
    build_graph,
    chain_plan,
    langgraph_available,
    next_stage,
    result_topic,
    stage_topics,
)
from .graphrag import get_graph_store
from .idempotency import get_idempotency
from .skills import get_skill_registry
from .vector_store import get_vector_store
from .writeback import WritebackConsumer

log = logging.getLogger("hm.runtime")

#: 编排模式：langgraph（默认，进程内整条链）| topic（旧路径，跨容器按阶段扩容）
DEFAULT_ORCHESTRATOR = "langgraph"
ORCHESTRATOR_MODES = ("langgraph", "topic")

# 每个阶段一个 topic + 独立消费组（由 GRAPH_SPEC 派生：加阶段只改 graph.py）
STAGE_TOPICS: Dict[str, Tuple[str, str]] = stage_topics()
RESULT_TOPIC, RESULT_GROUP = result_topic()

# 保持模块级符号兼容：`from agent_service.app.runtime import chain_plan` 仍然可用
__all__ = [
    "AgentRuntime",
    "DEFAULT_ORCHESTRATOR",
    "GRAPH_SPEC",
    "ORCHESTRATOR_MODES",
    "RESULT_STAGE",
    "RESULT_TOPIC",
    "STAGE_TOPICS",
    "chain_plan",
    "get_runtime",
    "next_stage",
]


class StageFailed(RuntimeError):
    """单个阶段失败（已落 DLQ + _mark_failure，交给上层决定是否中断整条链）。"""

    def __init__(self, stage: str, reason: str) -> None:
        super().__init__(f"{stage}: {reason}")
        self.stage = stage
        self.reason = reason


class _GraphAbort(RuntimeError):
    """图内节点失败后用于中止本次 invoke（失败已记账，不再重复 DLQ）。"""

    def __init__(self, stage: str) -> None:
        super().__init__(f"graph aborted at {stage}")
        self.stage = stage


def _snapshot(ticket: Ticket) -> Dict[str, Any]:
    snap = snapshot_from_orm(ticket).model_dump(mode="json")
    snap["extra_info"] = ticket.extra_info or {}
    snap["resolution"] = ticket.resolution_note or ""
    snap["function_module"] = ""
    return snap


class AgentRuntime:
    """两条链路 + 5 个 Agent + 1 个回流消费者的编排器。"""

    def __init__(self) -> None:
        self.settings = get_settings()
        self._bus = None
        self._started = False
        self._warm_report: Dict[str, Any] = {"status": "idle"}
        self._owns_bus = not self.settings.agent_embedded
        self.writeback = WritebackConsumer()
        self.idempotency = get_idempotency()
        self.events_handled = 0
        self.events_dropped = 0
        self.duplicates = 0
        self.failed = 0
        self.last_error = ""
        # ---- 编排模式（默认 langgraph；缺 langgraph 包时自动退回 topic） ----
        self.orchestrator = self._resolve_orchestrator()
        self._graph: Any = None
        self._graph_lock = asyncio.Lock()
        self._checkpoint_kind = "none"
        self._sqlite_conn: Any = None
        self._stats: Dict[str, Dict[str, Any]] = {
            name: {
                "stage": name,
                "topic": topic,
                "group": group,
                "processed": 0,
                "failed": 0,
                "total_ms": 0,
                "last_at": None,
                "last_ticket": "",
            }
            for name, (topic, group) in STAGE_TOPICS.items()
        }
        self._stats[RESULT_STAGE] = {
            "stage": RESULT_STAGE,
            "topic": RESULT_TOPIC,
            "group": RESULT_GROUP,
            "processed": 0,
            "failed": 0,
            "total_ms": 0,
            "last_at": None,
            "last_ticket": "",
        }

    # ------------------------------------------------------------------ #
    # 编排模式解析
    # ------------------------------------------------------------------ #
    @staticmethod
    def _requested_orchestrator() -> str:
        raw = (os.getenv("HM_ORCHESTRATOR") or DEFAULT_ORCHESTRATOR).strip().lower()
        if raw not in ORCHESTRATOR_MODES:
            log.warning("未知 HM_ORCHESTRATOR=%s，回退 %s", raw, DEFAULT_ORCHESTRATOR)
            return DEFAULT_ORCHESTRATOR
        return raw

    def _resolve_orchestrator(self) -> str:
        requested = self._requested_orchestrator()
        if requested == "langgraph" and not langgraph_available():
            log.warning("HM_ORCHESTRATOR=langgraph 但 langgraph 不可用，降级 topic 模式")
            return "topic"
        return requested

    def _checkpoint_mode(self) -> str:
        """checkpoint 的**配置意图**（图还没编译时也能如实报告，别显示 none）。"""
        if self.orchestrator != "langgraph":
            return "none"
        if self._checkpoint_kind != "none":
            return self._checkpoint_kind
        wanted = (os.getenv("HM_LANGGRAPH_CHECKPOINT") or "memory").strip().lower()
        return "sqlite" if wanted == "sqlite" else "memory"

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    def attach(self, bus) -> "AgentRuntime":
        self._bus = bus
        return self

    @property
    def bus(self):
        if self._bus is None:
            from backend.app.services.bus import get_bus  # 同仓库共享消息组件

            self._bus = get_bus()
        return self._bus

    async def start(self) -> None:
        if self._started:
            return
        bus = self.bus
        bus.subscribe(Topics.EVENTS, self.handle_event, group="hm-orchestrator")
        if self.orchestrator == "topic":
            # 旧路径：每个阶段独立订阅、独立消费组，逐站接力（跨容器 scale 用）
            for stage, (topic, group) in STAGE_TOPICS.items():
                bus.subscribe(topic, self._stage_handler(stage), group=group)
        else:
            # langgraph 模式：整条链在进程内跑，不订阅阶段 topic —— 从源头杜绝
            # 「节点 + 消费者」双重执行；Topic 只保留初始事件与回流（外部可投递）
            log.info("langgraph 模式：阶段 topic 不订阅，链路在进程内由 StateGraph 执行")
        bus.subscribe(Topics.RESULT, self.handle_result, group=RESULT_GROUP)
        await bus.start()
        self._started = True
        self._warm_retrieval()
        log.info(
            "Agent 运行时启动：编排=%s，%d 阶段 topic + 事件入口 + 回流，链路=推荐/闭环",
            self.orchestrator,
            len(STAGE_TOPICS),
        )

    def _warm_retrieval(self) -> None:
        """后台预热向量层/精排层：2.3 GB 权重加载 13.6s，不能让首单把它算进检索预算。"""
        if not bool(getattr(self.settings, "rerank_warmup", True)):
            return
        try:
            import threading

            from agent_service.app.retrieval import warm_models

            def _run() -> None:
                try:
                    report = warm_models()
                    log.info("检索层预热完成：%s", report)
                    self._warm_report = report
                except Exception as exc:  # pragma: no cover - 预热失败不影响服务
                    log.warning("检索层预热失败（不影响链路，首单自行加载）：%s", exc)

            self._warm_report = {"status": "warming"}
            threading.Thread(target=_run, name="retrieval-warmup", daemon=True).start()
        except Exception as exc:  # pragma: no cover
            log.warning("检索层预热线程未启动：%s", exc)

    async def stop(self) -> None:
        self._started = False
        if self._sqlite_conn is not None:
            try:
                await self._sqlite_conn.close()
            except Exception:  # pragma: no cover - 关闭失败不影响退出
                log.warning("关闭 langgraph SqliteSaver 连接失败", exc_info=True)
            self._sqlite_conn = None
            self._graph = None
        if self._owns_bus and self._bus is not None:
            await self._bus.stop()

    # ------------------------------------------------------------------ #
    # 入口：工单变更事件
    # ------------------------------------------------------------------ #
    async def handle_event(self, message: Dict[str, Any]) -> None:
        after = message.get("after") or {}
        ticket_no = after.get("ticket_no") or message.get("ticket_no") or ""
        event_type = message.get("event_type") or "ticket.updated"
        key = message.get("idempotency_key") or f"{ticket_no}:{event_type}"
        trace_id = message.get("trace_id") or new_trace_id()

        if not ticket_no:
            self.events_dropped += 1
            return

        try:
            with session_scope() as db:
                if not self.idempotency.acquire(f"event:{key}", stage="orchestrator", db=db):
                    self.duplicates += 1
                    log.info("重复事件丢弃：%s", key)
                    return
                ticket = db.execute(
                    select(Ticket).where(Ticket.ticket_no == ticket_no)
                ).scalar_one_or_none()
                if ticket is None:
                    self.events_dropped += 1
                    log.warning("事件指向不存在的工单：%s", ticket_no)
                    return

                chain = "closure" if ticket.status == "closed" else "recommend"
                run = AgentRun(
                    trace_id=trace_id,
                    ticket_id=ticket.id,
                    ticket_no=ticket.ticket_no,
                    event_type=event_type,
                    chain=chain,
                    status="running",
                    current_agent="classify",
                )
                db.add(run)
                db.flush()
                run_id = run.id

                payload: Dict[str, Any] = { ##payload 是随链路一起传递的累计数据包。每个阶段读取上游写入的内容，再把自己的产出合并进去，交给下一个阶段。最后由回写阶段读取它，写进工单。
                    "snapshot": _snapshot(ticket),
                    "event_type": event_type,
                    "event_id": message.get("event_id"),
                    "changed_fields": message.get("changed_fields") or [],
                    "chain": chain,
                    "tokens": 0,
                    "latency_ms": 0,
                }
                if chain == "closure":
                    payload["verdict"] = judge_closure(db, payload["snapshot"])
                ticket.ai_status = "processing"
                ticket.ai_trace_id = trace_id

            first = chain_plan(chain, payload)[0]
            self.events_handled += 1
            log.info("事件入队 %s(%s) 链路=%s 首站=%s 编排=%s", ticket_no, event_type, chain, first, self.orchestrator)
            envelope = {
                "schema_version": 1,
                "trace_id": trace_id,
                "run_id": run_id,
                "stage": first,
                "ticket_id": payload["snapshot"]["id"],
                "ticket_no": ticket_no,
                "chain": chain,
                "idempotency_key": key,
                "attempt": 0,
                "payload": payload,
            }
            if self.orchestrator == "langgraph":
                # 进程内跑完整条链：阶段节点不再 publish，只有失败才会进 DLQ
                await self._run_graph(envelope)
            else:
                await self._dispatch(envelope, first)
        except Exception as exc:  # 入口异常不能吞掉，落 DLQ 并标记
            self.failed += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("事件处理失败 %s", ticket_no)
            await self._to_dlq(message, str(exc))

    # ------------------------------------------------------------------ #
    # 各阶段消费者
    # ------------------------------------------------------------------ #
    def _stage_handler(self, stage: str):
        async def _handler(message: Dict[str, Any]) -> None:
            await self.handle_stage(stage, message)

        return _handler

    async def handle_stage(self, stage: str, message: Dict[str, Any]) -> None:
        """topic 模式：单阶段消费 → 落库 → 按 chain_plan 投下一站。

        langgraph 模式下阶段由图的节点直接调用 `_execute_stage`，不会走这里。
        """
        try:
            payload, executed = await self._execute_stage(stage, message)
        except StageFailed as exc:  # 失败已记账 + 标记工单，这里只补 DLQ
            await self._to_dlq({**message, "stage": stage}, exc.reason)
            return
        if not executed:  # 幂等命中：不推进链路（与原行为一致）
            return

        nxt = next_stage(message.get("chain") or "recommend", stage, payload)
        if nxt is None:
            await self._to_dlq({**message, "stage": stage}, f"stage {stage} 无后继")
            return
        await self._dispatch({**message, "stage": nxt, "payload": payload}, nxt)

    async def _execute_stage(self, stage: str, message: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """跑一个阶段并落库（两种模式共用）：返回 (payload, 是否真正执行)。

        - 幂等键 f"{idempotency_key}:{stage}" 命中 → 返回 (原 payload, False)；
        - 执行成功 → AgentStep / AgentRun 计数 / payload 合并 / token 累加；
        - 执行失败 → _mark_failure + 抛 StageFailed（DLQ 由调用方补，避免重复投递）。
        """
        stat = self._stats.get(stage)
        ticket_no = message.get("ticket_no") or ""
        run_id = int(message.get("run_id") or 0)
        payload = dict(message.get("payload") or {})
        chain = message.get("chain") or "recommend"
        key = f"{message.get('idempotency_key')}:{stage}"
        started = time.perf_counter()

        try:
            with session_scope() as db:
                if not self.idempotency.acquire(key, stage=stage, db=db):
                    self.duplicates += 1
                    return payload, False
                ctx = AgentContext(
                    db=db,
                    snapshot=payload.get("snapshot") or {},
                    run_id=run_id,
                    trace_id=message.get("trace_id") or new_trace_id(),
                    chain=chain,
                    payload=payload,
                )
                agent = get_agent(stage)
                output = await agent.run(ctx)
                elapsed = int((time.perf_counter() - started) * 1000)
                # 进程被挂起 / 网络长时间阻塞时会量出离谱耗时，按超时上限截断，避免污染大屏指标
                elapsed = max(0, min(elapsed, int(self.settings.agent_timeout_seconds * 1000)))

                data = output.data or {}
                if stage == "classify":
                    payload["classification"] = data
                    self._maybe_discover_category(db, data, ticket_no)
                elif stage == "extract":
                    payload["extraction"] = data
                elif stage == "recommend":
                    payload["recommendation"] = data
                    payload["retrieval"] = payload.get("retrieval") or {}
                elif stage == "talktrack":
                    payload["talktrack"] = data
                elif stage == "deposit":
                    payload["deposit"] = data

                payload["tokens"] = int(payload.get("tokens") or 0) + int(output.tokens or 0)
                payload["latency_ms"] = int(payload.get("latency_ms") or 0) + elapsed

                db.add(
                    AgentStep(
                        run_id=run_id,
                        agent=stage,
                        status=output.status,
                        input_summary=ctx.text[:400],
                        output={
                            "data": data,
                            "mode": output.mode,
                            "confidence": output.confidence,
                            "trace": output.trace,
                        },
                        model=(output.trace or {}).get("model") or "",
                        tokens=int(output.tokens or 0),
                        latency_ms=elapsed,
                        error=output.error or "",
                    )
                )
                run = db.get(AgentRun, run_id) if run_id else None
                if run is not None:
                    run.current_agent = stage
                    run.steps_count = int(run.steps_count or 0) + 1
                    run.tokens = int(run.tokens or 0) + int(output.tokens or 0)

            if stat is not None:
                stat["processed"] += 1
                stat["total_ms"] += elapsed
                stat["last_at"] = time.time()
                stat["last_ticket"] = ticket_no

            log.info("阶段 %s 完成 %s → %.2f (%dms)", stage, ticket_no, output.confidence, elapsed)
            return payload, True
        except Exception as exc:
            self.failed += 1
            self.last_error = f"{stage}: {type(exc).__name__}: {exc}"
            if stat is not None:
                stat["failed"] += 1
            log.exception("阶段 %s 失败 %s", stage, ticket_no)
            self._mark_failure(run_id, stage, str(exc))
            raise StageFailed(stage, f"{type(exc).__name__}: {exc}") from exc

    # ------------------------------------------------------------------ #
    # langgraph：节点实现 + 图执行
    # ------------------------------------------------------------------ #
    def _stage_message(self, state: GraphState, stage: str) -> Dict[str, Any]:
        """把图状态还原成与 topic 模式完全同构的阶段信封。"""
        return {
            "schema_version": 1,
            "trace_id": state.get("trace_id") or "",
            "run_id": state.get("run_id") or 0,
            "stage": stage,
            "ticket_id": state.get("ticket_id") or 0,
            "ticket_no": state.get("ticket_no") or "",
            "chain": state.get("chain") or "recommend",
            "idempotency_key": state.get("idempotency_key") or "",
            "attempt": int(state.get("attempt") or 0),
            "payload": dict(state.get("payload") or {}),
        }

    def _graph_stage_node(self, stage: str) -> Callable[[GraphState], Awaitable[Dict[str, Any]]]:
        """生成 agent 阶段节点：复用 `_execute_stage`，不 publish 下一站。"""

        async def _node(state: GraphState) -> Dict[str, Any]:
            message = self._stage_message(state, stage)
            try:
                payload, _executed = await self._execute_stage(stage, message)
            except StageFailed as exc:
                await self._to_dlq({**message, "stage": stage}, exc.reason)
                raise _GraphAbort(stage) from exc
            return {
                "stage": stage,
                "payload": payload,
                "steps": list(state.get("steps") or []) + [stage],
            }

        return _node

    async def _graph_writeback_node(self, state: GraphState) -> Dict[str, Any]:
        """图的终点：复用唯一写回点 handle_result（不 publish，避免双重写回）。"""
        message = self._stage_message(state, RESULT_STAGE)
        await self.handle_result(message)
        return {
            "stage": RESULT_STAGE,
            "steps": list(state.get("steps") or []) + ["writeback"],
        }

    def _graph_nodes(self) -> Dict[str, Callable[[GraphState], Awaitable[Dict[str, Any]]]]:
        nodes: Dict[str, Callable[[GraphState], Awaitable[Dict[str, Any]]]] = {
            name: self._graph_stage_node(name) for name in STAGE_TOPICS
        }
        nodes["writeback"] = self._graph_writeback_node
        return nodes

    async def _open_sqlite_saver(self) -> Any:
        """HM_LANGGRAPH_CHECKPOINT=sqlite 时尝试 AsyncSqliteSaver；任何失败都降级。"""
        try:
            import aiosqlite
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

            from common.config import DATA_DIR

            path = DATA_DIR / "langgraph.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(str(path))
            saver = AsyncSqliteSaver(conn)
            await saver.setup()
            self._sqlite_conn = conn
            self._checkpoint_kind = "sqlite"
            log.info("LangGraph checkpoint = SqliteSaver(%s)", path)
            return saver
        except Exception as exc:
            log.warning("SqliteSaver 不可用，自动降级 MemorySaver：%s", exc)
            self._checkpoint_kind = "memory"
            return None

    async def _ensure_graph(self) -> Any:
        """惰性编译图（同进程复用；sqlite 连接在 stop() 时关闭）。"""
        if self._graph is not None:
            return self._graph
        async with self._graph_lock:
            if self._graph is not None:
                return self._graph
            checkpointer: Any = None
            mode = (os.getenv("HM_LANGGRAPH_CHECKPOINT") or "memory").strip().lower()
            if mode == "sqlite":
                checkpointer = await self._open_sqlite_saver()
            if checkpointer is None:
                from langgraph.checkpoint.memory import MemorySaver

                checkpointer = MemorySaver()
                if self._checkpoint_kind == "none":
                    self._checkpoint_kind = "memory"
            self._graph = build_graph(self._graph_nodes(), checkpointer=checkpointer)
            log.info("StateGraph 编译完成：checkpoint=%s recursion_limit=%d", self._checkpoint_kind, RECURSION_LIMIT)
            return self._graph

    async def _run_graph(self, envelope: Dict[str, Any]) -> None:
        """langgraph 模式入口：进程内跑完整条链（失败已在节点内记账 + DLQ）。"""
        payload = dict(envelope.get("payload") or {})
        state: GraphState = {
            "trace_id": envelope.get("trace_id") or "",
            "run_id": envelope.get("run_id") or 0,
            "ticket_id": envelope.get("ticket_id") or 0,
            "ticket_no": envelope.get("ticket_no") or "",
            "chain": envelope.get("chain") or "recommend",
            "idempotency_key": envelope.get("idempotency_key") or "",
            "attempt": int(envelope.get("attempt") or 0),
            "payload": payload,
            "verdict": dict(payload.get("verdict") or {}),
            "steps": [],
        }
        # thread_id 用 trace_id 隔离：同一工单的两次分析互不串 checkpoint
        config = {
            "configurable": {"thread_id": f"{state['ticket_no']}:{state['trace_id']}"},
            "recursion_limit": RECURSION_LIMIT,
        }
        app = await self._ensure_graph()
        try:
            await app.ainvoke(state, config=config)
        except _GraphAbort as exc:
            log.info("链路在 %s 阶段中止（失败已入 DLQ）", exc.stage)
        except Exception as exc:  # 图本身出错（编译/序列化）→ 兜底失败 + DLQ
            self.failed += 1
            self.last_error = f"graph: {type(exc).__name__}: {exc}"
            log.exception("langgraph 执行失败 %s", state["ticket_no"])
            await self._to_dlq(envelope, f"graph: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ #
    # 结果回流
    # ------------------------------------------------------------------ #
    async def handle_result(self, message: Dict[str, Any]) -> None:
        # 回流消费者只认 payload；把信封上的路由信息补进去，避免写回时丢工单号
        payload = dict(message.get("payload") or {})
        payload.setdefault("ticket_no", message.get("ticket_no") or "")
        payload.setdefault("trace_id", message.get("trace_id") or "")
        payload.setdefault("run_id", message.get("run_id"))
        payload.setdefault("chain", message.get("chain"))
        await self.writeback.handle({**message, "payload": payload})
        stat = self._stats[RESULT_STAGE]
        stat["processed"] += 1
        stat["last_at"] = time.time()
        stat["last_ticket"] = (message.get("payload") or {}).get("ticket_no") or ""

    async def _dispatch(self, message: Dict[str, Any], stage: str) -> None:
        if stage == RESULT_STAGE:
            await self.bus.publish(Topics.RESULT, message)
            return
        topic = STAGE_TOPICS[stage][0]
        await self.bus.publish(topic, message)

    # ------------------------------------------------------------------ #
    # 辅助
    # ------------------------------------------------------------------ #
    def _maybe_discover_category(self, db, data: Dict[str, Any], ticket_no: str) -> None:
        """分类结果里出现本体没有的问题类别时，自动登记为新实体（文章里的「本体自动发现」）。"""
        code = (data.get("problem_type") or "").strip()
        if not code:
            return
        try:
            store = get_graph_store()
            known = {e.code for e in store.entities(db)}
            if code in known:
                return
            store.discover_problem(
                db,
                name=data.get("problem_type_label") or code,
                business_line=data.get("business_line") or "",
                evidence=f"{ticket_no} {(data.get('reasoning') or '')[:160]}",
            )
            log.info("本体自动发现新问题类别：%s（来自 %s）", code, ticket_no)
        except Exception as exc:  # 发现失败不影响主链路
            log.warning("本体自动发现失败：%s", exc)

    def _mark_failure(self, run_id: int, stage: str, error: str) -> None:
        try:
            with session_scope() as db:
                run = db.get(AgentRun, run_id) if run_id else None
                if run is not None:
                    run.status = "failed"
                    run.error = error[:900]
                    run.current_agent = stage
                    run.finished_at = run.finished_at or None
                ticket = None
                if run is not None:
                    ticket = db.get(Ticket, run.ticket_id)
                if ticket is not None:
                    ticket.ai_status = "failed"
                    ticket.ai_summary = f"AI 分析失败：{error[:200]}"
        except Exception:
            log.exception("标记失败状态时出错")

    async def _to_dlq(self, message: Dict[str, Any], error: str) -> None:
        try:
            await self.bus.publish(
                Topics.DLQ,
                {
                    "trace_id": message.get("trace_id") or new_trace_id(),
                    "stage": message.get("stage"),
                    "ticket_no": message.get("ticket_no"),
                    "error": str(error)[:900],
                    "payload": message.get("payload"),
                },
            )
        except Exception:
            log.exception("投递 DLQ 失败")

    # ------------------------------------------------------------------ #
    # 手动触发（演示/联调用）
    # ------------------------------------------------------------------ #
    async def trigger(self, ticket_no: str, chain: Optional[str] = None) -> Dict[str, Any]:
        with session_scope() as db:
            ticket = db.execute(
                select(Ticket).where(Ticket.ticket_no == ticket_no)
            ).scalar_one_or_none()
            if ticket is None:
                return {"ok": False, "detail": "ticket-not-found"}
            chain = chain or ("closure" if ticket.status == "closed" else "recommend")
            event = {
                "event_type": "ticket.manual",
                "event_id": new_trace_id(),
                "trace_id": new_trace_id(),
                "idempotency_key": f"{ticket_no}:manual:{new_trace_id()[:8]}",
                "after": snapshot_from_orm(ticket).model_dump(mode="json"),
            }
        await self.handle_event(event)
        return {"ok": True, "ticket_no": ticket_no, "chain": chain}

    # ------------------------------------------------------------------ #
    # 状态
    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        agents = []
        for name, st in self._stats.items():
            processed = st["processed"]
            agents.append(
                {
                    "agent": name,
                    "label": ("方案回流" if name == RESULT_STAGE else f"{name} agent"),
                    "status": "running" if self._started else "idle",
                    "topic": st["topic"],
                    "group": st["group"],
                    "processed": processed,
                    "failed": st["failed"],
                    "avg_latency_ms": int(st["total_ms"] / processed) if processed else 0,
                    "last_at": st["last_at"],
                    "last_ticket": st["last_ticket"],
                }
            )
        try:
            graph_stats = get_graph_store().stats()
        except Exception:
            graph_stats = {}
        return {
            "ok": True,
            "service": "hm-agent",
            "mode": "embedded" if self.settings.agent_embedded else "standalone",
            "started": self._started,
            "orchestrator": self.orchestrator,
            "orchestrator_requested": self._requested_orchestrator(),
            "orchestrator_checkpoint": self._checkpoint_mode(),
            "orchestrator_spec": GRAPH_SPEC["version"],
            "retrieval_warmup": self._warm_report,
            "chains": {
                "recommend": chain_plan("recommend", {}),
                "closure_resolved": chain_plan("closure", {"verdict": {"resolved": True}}),
                "closure_unresolved": chain_plan("closure", {"verdict": {"resolved": False}}),
            },
            "agents": agents,
            "counters": {
                "events_handled": self.events_handled,
                "events_dropped": self.events_dropped,
                "duplicates": self.duplicates + self.idempotency.stats().get("duplicates_dropped", 0),
                "failed": self.failed,
                "last_error": self.last_error,
            },
            "bus": self.bus.stats() if self._bus is not None else {},
            "idempotency": self.idempotency.stats(),
            "vector_store": get_vector_store().stats(),
            "graph": graph_stats,
            "skills": get_skill_registry().stats(),
            "writeback": self.writeback.stats(),
        }


_runtime: Optional[AgentRuntime] = None


def get_runtime() -> AgentRuntime:
    global _runtime
    if _runtime is None:
        _runtime = AgentRuntime()
    return _runtime
