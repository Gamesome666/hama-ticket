"""编排层一致性（第 22 项）：GRAPH_SPEC 是唯一真相源，runtime 的派生值必须与它一致。

这组断言的价值在于「加阶段只改一处」这个承诺：如果有人手改了 runtime.STAGE_TOPICS
或 chain_plan 而忘了 graph.GRAPH_SPEC（或反之），这里立刻红，而不是等某条链静默断在半路、
工单卡在 ai_status=processing 才发现。
"""
from __future__ import annotations

import pytest

import agent_service.app.runtime as runtime
from agent_service.app import graph


def test_runtime_stage_topics_is_derived_from_spec():
    """runtime.STAGE_TOPICS 必须等于 graph.stage_topics()（含 topic 与消费组）。"""
    assert runtime.STAGE_TOPICS == graph.stage_topics()


def test_runtime_result_topic_is_derived_from_spec():
    """回流 topic/消费组同源。"""
    assert (runtime.RESULT_TOPIC, runtime.RESULT_GROUP) == graph.result_topic()
    assert runtime.RESULT_TOPIC == graph.Topics.RESULT


def test_spec_topics_and_groups_are_unique():
    """每个节点独占 topic 与消费组，否则两个阶段会互相抢消息。"""
    topics = [node["topic"] for node in graph.GRAPH_SPEC["nodes"]]
    groups = [node["group"] for node in graph.GRAPH_SPEC["nodes"]]
    assert len(topics) == len(set(topics))
    assert len(groups) == len(set(groups))


def test_spec_nodes_cover_agent_and_writeback():
    """6 个节点：5 个 agent 阶段 + 1 个唯一写回点。"""
    assert graph.node_names() == [
        "classify",
        "extract",
        "recommend",
        "talktrack",
        "deposit",
        "writeback",
    ]
    assert graph.agent_stages() == ["classify", "extract", "recommend", "talktrack", "deposit"]
    assert graph.GRAPH_SPEC["terminal"] == "writeback"


@pytest.mark.parametrize(
    "chain,verdict,expected",
    [
        ("recommend", {}, ["classify", "extract", "recommend", "talktrack", "result"]),
        ("closure", {"resolved": True}, ["classify", "deposit", "result"]),
        ("closure", {"resolved": False}, ["classify", "talktrack", "result"]),
        # 让调用方顺手把整个 payload 传进来也不会走错分支（历史坑：未解决却沉淀经验）
        ("closure", {"verdict": {"resolved": True}}, ["classify", "deposit", "result"]),
        ("closure", {"verdict": {"resolved": False}}, ["classify", "talktrack", "result"]),
    ],
)
def test_chain_plan_matches_agent_step_contract(chain, verdict, expected):
    """三条链的计划与 AgentStep 顺序契约逐段对齐。"""
    assert runtime.chain_plan(chain, {"verdict": verdict}) == expected
    assert graph.chain_plan(chain, {"verdict": verdict}) == expected


def test_next_stage_walks_whole_plan_then_stops():
    plan = runtime.chain_plan("recommend", {})
    walked = [plan[0]]
    cur = plan[0]
    while True:
        nxt = runtime.next_stage("recommend", cur, {})
        if nxt is None:
            break
        walked.append(nxt)
        cur = nxt
    assert walked == plan
    # 终点的下一步必须是 None，而不是回到开头成环
    assert runtime.next_stage("recommend", plan[-1], {}) is None


@pytest.mark.parametrize(
    "chain,verdict,expected",
    [
        ("recommend", {}, "extract"),
        ("closure", {"resolved": True}, "deposit"),
        ("closure", {"resolved": False}, "talktrack"),
    ],
)
def test_route_after_classify_is_pure(chain, verdict, expected):
    """条件边是确定性纯函数：只读 chain/verdict，重复调用结果一致。"""
    state = {"chain": chain, "verdict": verdict}
    first = graph.route_after_classify(state)
    second = graph.route_after_classify(dict(state))
    assert first == expected == second
    # 入参不被修改
    assert state == {"chain": chain, "verdict": verdict}


def test_route_after_classify_never_reads_payload():
    """payload 里塞垃圾也不影响分支（避免「读 payload 猜链路」的隐式耦合）。"""
    state = {
        "chain": "closure",
        "verdict": {"resolved": True},
        "payload": {"classification": {"business_line": "photo_search"}, "verdict": {"resolved": False}},
    }
    assert graph.route_after_classify(state) == "deposit"


def test_graph_edges_are_wellformed_and_terminal_is_sink():
    """边只能连接真实节点；除 terminal 外每个节点都必须有出边（否则链会静默断在这里）。"""
    nodes = set(graph.node_names())
    out_edges: dict[str, list[str]] = {name: [] for name in nodes}
    for src, dst in graph.GRAPH_SPEC["edges"]:
        assert src in nodes and dst in nodes
        out_edges[src].append(dst)
    # 条件边也算出边
    for src, mapping in graph.GRAPH_SPEC["branches"].items():
        assert src in nodes
        for target in mapping.values():
            assert target in nodes
            out_edges[src].append(target)

    terminal = graph.GRAPH_SPEC["terminal"]
    assert out_edges[terminal] == []  # 终点是汇点，不再指向别的节点

    unreachable_sources = [name for name, out in out_edges.items() if not out and name != terminal]
    assert unreachable_sources == []  # 悬空节点 = 链路静默断点


def test_recursion_limit_is_bounded():
    """条件边写错成环时必须被拦下，而不是静默死循环。"""
    assert graph.RECURSION_LIMIT == graph.GRAPH_SPEC["recursion_limit"]
    assert 5 <= graph.RECURSION_LIMIT <= 50


def test_runtime_status_exposes_orchestrator_contract():
    """status() 的编排口径：配置意图与实际解析结果分开报。"""
    rt = runtime.AgentRuntime()
    status = rt.status()
    for key in ("orchestrator", "orchestrator_requested", "orchestrator_checkpoint", "orchestrator_spec"):
        assert key in status
    assert status["orchestrator"] in runtime.ORCHESTRATOR_MODES
    # 派生契约仍在（大屏与轨迹都读它）
    assert status["chains"]["recommend"][0] == "classify"
    assert status["chains"]["recommend"][-1] == "result"
    assert status["chains"]["closure_resolved"][1] == "deposit"
    assert status["chains"]["closure_unresolved"][1] == "talktrack"
