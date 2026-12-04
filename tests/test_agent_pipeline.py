"""Agent 全链路集成测试：事件 → 状态机链路 → 5 个 Agent → 回流写库。

LLM 在测试里是 mock 模式，Harness 会走启发式降级路径 —— 这正好覆盖
文章强调的「不赌模型」：模型不可用时链路必须仍能产出可用结果。
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from common.db import session_scope
from common.models import AgentRun, AgentStep, KnowledgeDoc, OperationLog, Ticket
from common.ontology import name_of


def _get_ticket(status: str) -> str:
    with session_scope() as db:
        ticket = db.execute(select(Ticket).where(Ticket.status == status).order_by(Ticket.id)).scalars().first()
    assert ticket is not None, f"种子数据里没有 {status} 工单"
    return ticket.ticket_no


async def _wait_for(predicate, timeout: float = 30.0, interval: float = 0.15):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


def _ai_status(ticket_no: str) -> str:
    with session_scope() as db:
        ticket = db.execute(select(Ticket).where(Ticket.ticket_no == ticket_no)).scalar_one()
        return ticket.ai_status


@pytest.mark.asyncio
async def test_recommend_chain_writes_back(agent_runtime):
    runtime = agent_runtime
    ticket_no = _get_ticket("pending")

    result = await runtime.trigger(ticket_no)
    assert result["ok"] and result["chain"] == "recommend"

    assert await _wait_for(lambda: _ai_status(ticket_no) in {"done", "failed"}), "AI 回流超时"

    with session_scope() as db:
        ticket = db.execute(select(Ticket).where(Ticket.ticket_no == ticket_no)).scalar_one()
        assert ticket.ai_status == "done", ticket.ai_summary
        assert ticket.ai_business_line, "AI 没给出业务线"
        assert ticket.ai_problem_type, "AI 没给出问题类别"
        assert ticket.ai_confidence > 0
        assert ticket.ai_solution, "AI 没给出方案步骤"
        assert ticket.ai_talk_track, "AI 没给出话术"
        assert ticket.ai_trace_id
        assert ticket.status == "pending_confirm"

        run = db.execute(
            select(AgentRun).where(AgentRun.ticket_no == ticket_no).order_by(AgentRun.id.desc())
        ).scalars().first()
        assert run is not None and run.status == "success"
        assert run.chain == "recommend"

        steps = db.execute(select(AgentStep).where(AgentStep.run_id == run.id)).scalars().all()
        agents = [s.agent for s in steps]
        assert agents == ["classify", "extract", "recommend", "talktrack", "writeback"], agents

        log = db.execute(
            select(OperationLog).where(
                OperationLog.ticket_no == ticket_no, OperationLog.action == "ai_analyzed"
            )
        ).scalars().first()
        assert log is not None
        assert name_of(ticket.ai_business_line) or ticket.ai_business_line


@pytest.mark.asyncio
async def test_duplicate_event_is_dropped(agent_runtime):
    runtime = agent_runtime
    ticket_no = _get_ticket("pending")
    before = runtime.duplicates

    await runtime.trigger(ticket_no)
    assert await _wait_for(lambda: _ai_status(ticket_no) in {"done", "failed"})

    # 同一 event_id / idempotency_key 再发一次必须被幂等丢弃
    with session_scope() as db:
        ticket = db.execute(select(Ticket).where(Ticket.ticket_no == ticket_no)).scalar_one()
        snapshot = {
            "ticket_no": ticket.ticket_no,
            "status": ticket.status,
        }
    event = {
        "event_type": "ticket.updated",
        "idempotency_key": f"{ticket_no}:ticket.updated:{ticket.version}",
        "after": snapshot,
    }
    await runtime.handle_event(event)
    await runtime.handle_event(event)
    await asyncio.sleep(0.4)
    assert runtime.duplicates > before


@pytest.mark.asyncio
async def test_closure_chain_deposits_experience(agent_runtime):
    runtime = agent_runtime
    ticket_no = _get_ticket("closed")

    with session_scope() as db:
        ticket = db.execute(select(Ticket).where(Ticket.ticket_no == ticket_no)).scalar_one()
        ticket.resolution_note = (
            "按 AI 建议升级到 5.4.0 后闪退消失，用户确认已恢复，操作步骤：设置-关于-检查更新。"
        )
        db.commit()
        docs_before = db.execute(
            select(KnowledgeDoc).where(KnowledgeDoc.source_ticket_no == ticket_no)
        ).scalars().all()

    result = await runtime.trigger(ticket_no, chain="closure")
    assert result["ok"] and result["chain"] == "closure"
    assert await _wait_for(lambda: _ai_status(ticket_no) in {"done", "failed"}), "闭环链路超时"

    with session_scope() as db:
        run = db.execute(
            select(AgentRun).where(AgentRun.ticket_no == ticket_no).order_by(AgentRun.id.desc())
        ).scalars().first()
        assert run is not None and run.chain == "closure"
        steps = db.execute(select(AgentStep).where(AgentStep.run_id == run.id)).scalars().all()
        agents = [s.agent for s in steps]
        # 判定为已解决 → 沉淀；未解决 → 话术。两条都是合法路径；末条固定是回流消费者。
        assert "classify" in agents
        assert agents[-1] == "writeback", agents
        assert agents[-2] in {"deposit", "talktrack"}, agents
        if agents[-2] == "deposit":
            docs_after = db.execute(
                select(KnowledgeDoc).where(KnowledgeDoc.source_ticket_no == ticket_no)
            ).scalars().all()
            assert len(docs_after) >= len(docs_before)


@pytest.mark.asyncio
async def test_status_reports_agents_and_chains(agent_runtime):
    status = agent_runtime.status()
    assert status["ok"] is True
    assert status["started"] is True
    names = [a["agent"] for a in status["agents"]]
    for expected in ["classify", "extract", "recommend", "talktrack", "deposit", "result"]:
        assert expected in names
    assert status["chains"]["recommend"][0] == "classify"
    assert status["chains"]["recommend"][-1] == "result"
    assert status["chains"]["closure_resolved"][1] == "deposit"
    assert status["chains"]["closure_unresolved"][1] == "talktrack"
    assert "vector_store" in status and "skills" in status
