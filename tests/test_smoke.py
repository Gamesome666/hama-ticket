"""冒烟：健康检查 / 元数据 / 登录 / 种子数据齐备。"""
from __future__ import annotations


def test_health(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] in ("ok", "degraded")
    assert data["database"]["ok"] is True


def test_meta(client):
    data = client.get("/api/meta").json()
    assert len(data["statuses"]) == 5
    assert len(data["roles"]) == 5
    assert {r["value"] for r in data["roles"]} == {
        "admin", "content_ops", "customer_service", "dev", "ops"
    }
    assert len(data["business_lines"]) == 6
    assert len(data["problem_types"]) == 10


def test_login_and_me(client, cs_headers):
    me = client.get("/api/auth/me", headers=cs_headers)
    assert me.status_code == 200
    assert me.json()["username"] == "cs01"
    assert me.json()["role"] == "customer_service"


def test_login_wrong_password(client):
    resp = client.post("/api/auth/login", json={"username": "cs01", "password": "wrongpass"})
    assert resp.status_code in (400, 401)


def test_seed_data_present(db_session):
    from sqlalchemy import func, select

    from common.models import (
        DutyRoster, KnowledgeChunk, OntologyEntity, OntologyRelation, RoleRouting, Skill, Ticket, User,
    )

    assert db_session.scalar(select(func.count(User.id))) >= 6
    assert db_session.scalar(select(func.count(Ticket.id))) >= 10
    assert db_session.scalar(select(func.count(OntologyEntity.id))) >= 38
    assert db_session.scalar(select(func.count(OntologyRelation.id))) >= 30
    assert db_session.scalar(select(func.count(RoleRouting.id))) >= 10
    assert db_session.scalar(select(func.count(DutyRoster.id))) >= 13
    assert db_session.scalar(select(func.count(Skill.id))) >= 5
    assert db_session.scalar(select(func.count(KnowledgeChunk.id))) >= 10
