"""AI 卡片 / 本体 / 技能 / 大屏 / 知识库 接口测试。"""
from __future__ import annotations

from sqlalchemy import select

from common.models import OperationLog, Skill, SkillVersion


def test_ai_runs_metrics_queue(client, admin_headers):
    r = client.get("/api/ai/runs?page=1&page_size=5", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "items" in body and body["total"] >= 1

    run_id = body["items"][0]["id"]
    r = client.get(f"/api/ai/runs/{run_id}", headers=admin_headers)
    assert r.status_code == 200 and "steps" in r.json()

    r = client.get("/api/ai/metrics?days=7", headers=admin_headers)
    assert r.status_code == 200
    metrics = r.json()
    assert "agents" in metrics and "runs" in metrics and "adoption" in metrics
    assert len(metrics["series"]) == 7

    r = client.get("/api/ai/queue", headers=admin_headers)
    assert r.status_code == 200 and "tickets" in r.json()


def test_ontology_types_graph_and_crud(client, admin_headers, ops_headers, cs_headers):
    r = client.get("/api/ontology/types", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["entity_types"]) == 6 and len(body["relation_types"]) == 5
    assert all(item["count"] > 0 for item in body["entity_types"])

    r = client.get("/api/ontology/graph?limit=80", headers=admin_headers)
    assert r.status_code == 200
    graph = r.json()
    assert graph["nodes"] and graph["edges"]

    r = client.get("/api/ontology/graph?focus=crash_on_launch", headers=admin_headers)
    assert r.status_code == 200 and r.json()["nodes"]

    # 客服无写权限
    r = client.post(
        "/api/ontology/entities",
        json={"type_code": "problem_category", "name": "夜间模式异常", "code": "night_mode_bug"},
        headers=cs_headers,
    )
    assert r.status_code == 403

    r = client.post(
        "/api/ontology/entities",
        json={"type_code": "problem_category", "name": "夜间模式异常", "code": "night_mode_bug"},
        headers=ops_headers,
    )
    assert r.status_code == 200, r.text
    entity_id = r.json()["entity"]["id"]

    r = client.post(
        "/api/ontology/entities",
        json={"type_code": "problem_category", "name": "夜间模式异常", "code": "night_mode_bug"},
        headers=ops_headers,
    )
    assert r.status_code == 400

    r = client.patch(
        f"/api/ontology/entities/{entity_id}",
        json={"status": "inactive", "props": {"severity": "low"}},
        headers=ops_headers,
    )
    assert r.status_code == 200 and r.json()["entity"]["status"] == "inactive"

    r = client.post(
        "/api/ontology/relations",
        json={
            "relation_code": "APPEARS_IN",
            "from_code": "night_mode_bug",
            "to_code": "video_course",
            "weight": 0.6,
        },
        headers=ops_headers,
    )
    assert r.status_code == 200, r.text
    rel_id = r.json()["relation"]["id"]

    r = client.delete(f"/api/ontology/relations/{rel_id}", headers=ops_headers)
    assert r.status_code == 200

    r = client.delete(f"/api/ontology/entities/{entity_id}", headers=ops_headers)
    assert r.status_code == 200

    # 内置实体不可删除
    r = client.get("/api/ontology/entities?keyword=crash", headers=admin_headers)
    static_id = r.json()["items"][0]["id"]
    r = client.delete(f"/api/ontology/entities/{static_id}", headers=ops_headers)
    assert r.status_code == 400

    r = client.get("/api/ontology/audits", headers=admin_headers)
    assert r.status_code == 200
    actions = [a["action"] for a in r.json()["items"]]
    assert "create_entity" in actions and "delete_entity" in actions

    r = client.get("/api/ontology/insights", headers=admin_headers)
    assert r.status_code == 200
    insights = r.json()
    assert "cross_line_problems" in insights and "hot_problems" in insights


def test_skills_lifecycle_and_hot_reload(client, admin_headers, ops_headers, cs_headers, db_session):
    r = client.get("/api/skills", headers=admin_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["total"] >= 5
    assert {s["code"] for s in body["stages"]} == {"extract", "recommend", "talktrack", "routing", "closure"}

    r = client.get("/api/skills/stages", headers=admin_headers)
    assert r.status_code == 200 and len(r.json()["items"]) == 5

    r = client.post(
        "/api/skills",
        json={
            "slug": "refund-tone",
            "name": "退款场景话术",
            "description": "涉及退费时先共情再给路径",
            "stage": "talktrack",
            "body_md": "## 步骤\n1. 先道歉\n2. 给处理时限",
            "publish": False,
        },
        headers=ops_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["skill"]["status"] == "draft"

    r = client.patch(
        "/api/skills/refund-tone",
        json={"body_md": "## 步骤\n1. 先道歉并说明原因\n2. 给处理时限\n3. 记录回访"},
        headers=ops_headers,
    )
    assert r.status_code == 200

    # 客服只读
    r = client.post("/api/skills/refund-tone/publish", json={"changelog": "x"}, headers=cs_headers)
    assert r.status_code == 403

    r = client.post("/api/skills/refund-tone/publish", json={"changelog": "首发"}, headers=ops_headers)
    assert r.status_code == 200, r.text
    published = r.json()
    assert published["skill"]["status"] == "published" and published["skill"]["version"] == 2

    r = client.post(
        "/api/skills/refund-tone/rollback", json={"version": 1, "changelog": "回滚"}, headers=ops_headers
    )
    assert r.status_code == 200
    assert r.json()["skill"]["version"] == 3

    r = client.get("/api/skills/refund-tone", headers=admin_headers)
    detail = r.json()
    assert len(detail["versions"]) == 3 and detail["skill"]["body_md"].startswith("## 步骤")

    r = client.delete("/api/skills/refund-tone", headers=ops_headers)
    assert r.status_code == 200
    skill = db_session.execute(select(Skill).where(Skill.slug == "refund-tone")).scalar_one()
    assert skill.status == "archived"

    logs = db_session.execute(select(OperationLog).where(OperationLog.action.like("skill_%"))).scalars().all()
    assert {log.action for log in logs} >= {"skill_create", "skill_publish", "skill_rollback", "skill_archive"}
    versions = db_session.execute(select(SkillVersion).where(SkillVersion.skill_id == skill.id)).scalars().all()
    assert len(versions) == 3


def test_dashboard_overview_agents_recent(client, admin_headers):
    r = client.get("/api/dashboard/overview?days=7", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tickets"]["total"] >= 12
    assert len(body["tickets"]["by_status"]) == 5
    assert len(body["series"]) == 7
    assert body["runs"]["total"] >= 1

    r = client.get("/api/dashboard/agents", headers=admin_headers)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["agent"] for i in items] == [
        "classify",
        "extract",
        "recommend",
        "talktrack",
        "deposit",
        "writeback",
    ]
    assert any(i["total"] > 0 for i in items)

    r = client.get("/api/dashboard/recent?limit=5", headers=admin_headers)
    assert r.status_code == 200
    recent = r.json()
    assert recent["runs"] and recent["tickets"]


def test_knowledge_docs_search_and_stats(client, admin_headers, ops_headers):
    r = client.get("/api/knowledge/docs?page_size=50", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] >= 13
    assert body["doc_types"]

    r = client.get("/api/knowledge/stats", headers=admin_headers)
    assert r.status_code == 200
    stats = r.json()
    assert stats["docs"] >= 13 and stats["chunks"] >= 13

    r = client.post(
        "/api/knowledge/docs",
        json={
            "title": "5.5.0 版本拍照搜题闪退排查手册",
            "doc_type": "business_doc",
            "business_line": "photo_search",
            "problem_type": "crash_on_launch",
            "content": "打开拍照搜题后立即闪退。先确认升级到 5.4.0 以上；再清缓存重试；仍闪退则抓 log 提研发。",
            "tags": ["闪退", "拍照搜题"],
            "quality": 0.9,
        },
        headers=ops_headers,
    )
    assert r.status_code == 200, r.text
    doc_id = r.json()["doc"]["id"]
    assert r.json()["doc"]["chunk_count"] >= 1

    r = client.get(f"/api/knowledge/docs/{doc_id}", headers=admin_headers)
    assert r.status_code == 200 and r.json()["chunks"]

    r = client.get("/api/knowledge/search?q=拍照搜题 闪退", headers=admin_headers)
    assert r.status_code == 200
    found = r.json()
    assert found["items"] and any(item["score"] > 0 for item in found["items"])

    r = client.delete(f"/api/knowledge/docs/{doc_id}", headers=ops_headers)
    assert r.status_code == 200
