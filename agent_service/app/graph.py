"""LangGraph 编排层：阶段顺序与条件分支的唯一真相源（GRAPH_SPEC）。

设计约束（与 runtime.py 的契约一一对应）：

1. **单一真相源**：`GRAPH_SPEC` 同时描述
   - 节点（agent 阶段 + writeback 回流节点）及其 topic / 消费组；
   - 三条链路的线性顺序（recommend / closure_resolved / closure_unresolved）；
   - 分类节点之后的条件分支表。
   `STAGE_TOPICS` / `chain_plan()` / `next_stage()` 全部由它派生，加阶段只改这一处。

2. **条件边是确定性纯函数**：`route_after_classify(state)` 只读 `state["chain"]` 与
   `state["verdict"]`，不碰 payload、不调模型、无副作用，可重复执行结果一致。

3. **两种执行模式共用同一份 spec**：
   - `langgraph`：`build_graph()` 编译 StateGraph，进程内跑完整条链；
   - `topic`：runtime 继续按 `chain_plan/next_stage` 逐站 publish（跨容器 scale 用）。

本模块不依赖 langgraph 的导入即可使用（`chain_plan` 等纯函数随时可调用）；
只有真正 `build_graph()` 时才惰性 import langgraph，缺包时由 runtime 降级到 topic 模式。
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypedDict

from common.events import Topics

log = logging.getLogger("hm.graph")

#: 图的最大步数（阶段数 5 + 回流 1，留足余量；防止条件边写错时死循环）
RECURSION_LIMIT = 20

#: 回流阶段在链路 plan 里的名字（对外保持 `result`，与 status()/测试一致）
RESULT_STAGE = "result"

# --------------------------------------------------------------------------- #
# 单一真相源
# --------------------------------------------------------------------------- #
GRAPH_SPEC: Dict[str, Any] = {
    "version": 1,
    "recursion_limit": RECURSION_LIMIT,
    "entry": "classify",
    "terminal": "writeback",
    # 节点：agent 阶段各自一个 topic + 独立消费组；writeback 是唯一写回点（节点名与
    # AgentStep.agent 对齐，topic 仍是 hm.agent.result / hm-writeback）
    "nodes": [
        {"name": "classify", "kind": "agent", "topic": Topics.CLASSIFY, "group": "hm-classify"},
        {"name": "extract", "kind": "agent", "topic": Topics.EXTRACT, "group": "hm-extract"},
        {"name": "recommend", "kind": "agent", "topic": Topics.RECOMMEND, "group": "hm-recommend"},
        {"name": "talktrack", "kind": "agent", "topic": Topics.TALKTRACK, "group": "hm-talktrack"},
        {"name": "deposit", "kind": "agent", "topic": Topics.DEPOSIT, "group": "hm-deposit"},
        {"name": "writeback", "kind": "writeback", "topic": Topics.RESULT, "group": "hm-writeback"},
    ],
    # 固定边（条件边单独在 branches 里）
    "edges": [
        ("extract", "recommend"),
        ("recommend", "talktrack"),
        ("talktrack", "writeback"),
        ("deposit", "writeback"),
    ],
    # 三条链路的线性阶段（不含回流）；chain_plan() 会补上 RESULT_STAGE
    "chains": {
        "recommend": ["classify", "extract", "recommend", "talktrack"],
        "closure_resolved": ["classify", "deposit"],
        "closure_unresolved": ["classify", "talktrack"],
    },
    # 条件边：分类之后按链路 + 闭环判定分流，映射值 = 下一节点名
    "branches": {
        "classify": {
            "recommend": "extract",
            "closure_resolved": "deposit",
            "closure_unresolved": "talktrack",
        }
    },
}


# --------------------------------------------------------------------------- #
# 由图派生出来的对外契约（名字/结构与改造前完全一致）
# --------------------------------------------------------------------------- #
def node_names() -> List[str]:
    return [node["name"] for node in GRAPH_SPEC["nodes"]]


def agent_stages() -> List[str]:
    """需要独立 topic + 消费组的 agent 阶段（不含 writeback 节点）。"""
    return [node["name"] for node in GRAPH_SPEC["nodes"] if node["kind"] == "agent"]


def stage_topics() -> Dict[str, Tuple[str, str]]:
    """{stage: (topic, group)} —— 正是原 runtime.STAGE_TOPICS 的内容。"""
    return {
        node["name"]: (node["topic"], node["group"])
        for node in GRAPH_SPEC["nodes"]
        if node["kind"] == "agent"
    }


def result_topic() -> Tuple[str, str]:
    for node in GRAPH_SPEC["nodes"]:
        if node["kind"] == "writeback":
            return node["topic"], node["group"]
    return Topics.RESULT, "hm-writeback"


def chain_key(chain: str, verdict: Optional[Dict[str, Any]]) -> str:
    """链路 key：recommend / closure_resolved / closure_unresolved（纯函数）。

    入参同时接受「verdict 本体」和「含 verdict 键的 payload」：调用方很容易顺手把
    payload 直接塞进来，静默走错分支（未解决却沉淀经验）比抛错难查得多。
    """
    if chain == "closure":
        v: Dict[str, Any] = verdict or {}
        if isinstance(v.get("verdict"), dict):
            v = v["verdict"]
        return "closure_resolved" if v.get("resolved") else "closure_unresolved"
    return "recommend"


def chain_plan(chain: str, payload: Dict[str, Any]) -> List[str]:
    """确定性的链路编排（由 GRAPH_SPEC 派生，返回结构不变）。

    待处理 → 方案推荐链路：分类 → 抽取 → 推荐 → 话术 → 回流
    已关单 → 闭环判定链路：分类 → 判定（已解决则沉淀 / 未解决则话术）→ 回流
    """
    key = chain_key(chain, (payload or {}).get("verdict") or {})
    return list(GRAPH_SPEC["chains"][key]) + [RESULT_STAGE]


def next_stage(chain: str, stage: str, payload: Dict[str, Any]) -> Optional[str]:
    plan = chain_plan(chain, payload)
    try:
        idx = plan.index(stage)
    except ValueError:
        return None
    return plan[idx + 1] if idx + 1 < len(plan) else None


# --------------------------------------------------------------------------- #
# 图状态与条件边
# --------------------------------------------------------------------------- #
class GraphState(TypedDict, total=False):
    """一条链路的运行状态（节点之间只通过这份 state 传值）。"""

    trace_id: str
    run_id: int
    ticket_id: int
    ticket_no: str
    chain: str
    idempotency_key: str
    attempt: int
    #: 阶段产出累计（与 topic 模式信封里的 payload 完全同构）
    payload: Dict[str, Any]
    #: 闭环判定结果，条件边只读它（从 payload.verdict 提到顶层便于纯函数判定）
    verdict: Dict[str, Any]
    #: 最近一次执行的阶段名
    stage: str
    #: 已执行节点顺序（诊断用，AgentStep 落库以数据库为准）
    steps: List[str]


def route_after_classify(state: GraphState) -> str:
    """分类之后的分支（确定性纯函数：只读 chain / verdict，绝不碰 payload）。"""
    key = chain_key(state.get("chain") or "recommend", state.get("verdict") or {})
    return GRAPH_SPEC["branches"]["classify"][key]


NodeFn = Callable[[GraphState], Awaitable[Dict[str, Any]]]


def langgraph_available() -> bool:
    """惰性探测 langgraph 是否可用（import 失败不影响 chain_plan 等纯函数）。"""
    try:
        import langgraph.graph  # noqa: F401
        from langgraph.checkpoint.memory import MemorySaver  # noqa: F401
    except Exception as exc:  # pragma: no cover - 环境缺包时才会走到
        log.warning("langgraph 不可用，编排将保持 topic 模式：%s", exc)
        return False
    return True


def build_graph(nodes: Dict[str, NodeFn], checkpointer: Any = None) -> Any:
    """按 GRAPH_SPEC 编译 StateGraph。

    参数
    ----
    nodes: {节点名: async 节点函数}，必须覆盖 GRAPH_SPEC["nodes"] 的全部名字。
    checkpointer: MemorySaver / AsyncSqliteSaver；None 表示不落 checkpoint。
    """
    try:
        from langgraph.graph import END, START, StateGraph
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"langgraph 未安装，无法编译 StateGraph：{exc}") from exc

    missing = [name for name in node_names() if name not in nodes]
    if missing:
        raise KeyError(f"节点实现缺失：{missing}")

    graph: Any = StateGraph(GraphState)
    for name in node_names():
        graph.add_node(name, nodes[name])

    graph.add_edge(START, GRAPH_SPEC["entry"])
    branch = GRAPH_SPEC["branches"][GRAPH_SPEC["entry"]]
    graph.add_conditional_edges(
        GRAPH_SPEC["entry"],
        route_after_classify,
        {target: target for target in sorted(set(branch.values()))},
    )
    for src, dst in GRAPH_SPEC["edges"]:
        graph.add_edge(src, dst)
    graph.add_edge(GRAPH_SPEC["terminal"], END)
    return graph.compile(checkpointer=checkpointer)
