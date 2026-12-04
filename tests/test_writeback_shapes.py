"""回流消费者对模型输出形状的鲁棒性：dict 不能塞进 TEXT 列。"""
from __future__ import annotations

from sqlalchemy import select

from agent_service.app.writeback import _evidence, _steps, _text, apply_result
from common.models import AgentRun, Ticket


def test_text_coercion_handles_nested_shapes():
    assert _text(" hi ") == "hi"
    assert _text({"talk_track": "hello"}) == "hello"
    assert _text({"segments": [{"text": "a"}, {"text": "b"}]}) == "a\n\nb"
    # 模型最常犯的错：把整段结构化结果再包一层
    assert _text({"talk_track": {"segments": [{"text": "x"}], "talk_track": "y"}}) == "y"
    assert _text(None) == ""
    assert _text(123) == "123"


def test_steps_and_evidence_normalized():
    assert _steps({"steps": [{"action": "升级"}, "重启"]}) == [
        {"step": 1, "action": "升级", "owner": ""},
        {"step": 2, "action": "重启", "owner": ""},
    ]
    assert _steps("oops") == []
    assert _evidence({"evidence": [{"title": "doc"}, "bad"]}) == [{"title": "doc"}]


def test_apply_result_survives_wrapped_payload(db_session):
    ticket = db_session.execute(select(Ticket).order_by(Ticket.id.desc())).scalars().first()
    run = AgentRun(trace_id="t-wrapped", ticket_id=ticket.id, ticket_no=ticket.ticket_no, chain="recommend", status="running")
    db_session.add(run)
    db_session.commit()

    result = apply_result(
        db_session,
        {
            "ticket_no": ticket.ticket_no,
            "run_id": run.id,
            "chain": "recommend",
            "classification": {"business_line": "photo_search", "problem_type": "crash_on_launch", "confidence": 0.8},
            "recommendation": {
                "summary": {"text": "命中 5.4.0 已知问题"},
                "steps": {"steps": [{"action": "引导升级 5.4.0", "owner": "客服"}]},
                "evidence": {"evidence": [{"title": "OCR 文档", "score": 0.7}]},
            },
            "talktrack": {"talk_track": {"segments": [{"text": "您好"}, {"text": "请升级"}], "talk_track": "您好，请升级到 5.4.0"}},
        },
    )
    assert result["ok"] is True

    db_session.expire_all()
    fresh = db_session.execute(select(Ticket).where(Ticket.ticket_no == ticket.ticket_no)).scalar_one()
    assert isinstance(fresh.ai_summary, str) and fresh.ai_summary == "命中 5.4.0 已知问题"
    assert isinstance(fresh.ai_talk_track, str) and "5.4.0" in fresh.ai_talk_track
    assert fresh.ai_solution == [{"step": 1, "action": "引导升级 5.4.0", "owner": "客服"}]
    assert fresh.ai_evidence == [{"title": "OCR 文档", "score": 0.7}]
