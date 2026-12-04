"""闭环链路 live 校验：关单带解决说明 → 判定是否真解决 → 沉淀经验或话术 → 回流。"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8010"


def call(method: str, path: str, token: str | None = None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def login(user: str, pwd: str) -> str:
    _, data = call("POST", "/api/auth/login", body={"username": user, "password": pwd})
    return data["access_token"]


def main() -> int:
    ok = True
    tok = login("cs01", "cs123456")
    admin = login("admin", "admin123")

    before = call("GET", "/api/knowledge/stats", admin)[1]
    docs_before = before["docs"]

    stamp = time.strftime("%H%M%S")
    status, created = call(
        "POST",
        "/api/tickets",
        tok,
        {
            "title": f"【闭环校验】升级到 5.4.0 后拍照搜题不再闪退 {stamp}",
            "content": "之前一进拍照搜题就闪退，按客服说的升级到 5.4.0 之后连续试了十几次都正常，问题已解决。",
            "device_model": "hm_pad_x2",
            "app_version": "5.4.0",
            "priority": "normal",
        },
    )
    assert status == 200, created
    no = created["ticket_no"]
    print(f"建单 {no}")

    # 等首次推荐链路跑完
    for _ in range(40):
        _, d = call("GET", f"/api/tickets/{no}", tok)
        if d["ai_status"] in ("done", "failed"):
            break
        time.sleep(3)
    print(f"首次分析 ai_status={d['ai_status']} chain={d['ai']['chain']}")

    # 关单并写解决说明 → 触发 closure 链路
    status, updated = call(
        "PATCH",
        f"/api/tickets/{no}",
        tok,
        {"status": "closed", "resolution_note": "已指导升级到 5.4.0，用户复测十几次均正常，确认已解决。"},
    )
    assert status == 200, updated
    print("关单完成，等待闭环链路")

    final = None
    for _ in range(40):
        _, d = call("GET", f"/api/tickets/{no}", tok)
        final = d
        if d["ai"]["chain"] == "closure" and d["ai_status"] in ("done", "failed"):
            break
        time.sleep(3)

    ai = final["ai"]
    verdict = ai.get("verdict") or ""
    print(
        f"闭环 chain={ai['chain']} verdict={verdict} label={ai.get('verdict_label')} next={ai.get('verdict_next')}"
    )
    print(f"解决说明已保存：{final.get('resolution')[:40] or '(空)'}")

    _, timeline = call("GET", f"/api/tickets/{no}/timeline", tok)
    runs = timeline.get("runs", [])
    closure_run = next((r for r in runs if r.get("chain") == "closure"), None)
    agents = []
    if closure_run:
        _, detail = call("GET", f"/api/ai/runs/{closure_run['id']}", admin)
        agents = [s["agent"] for s in detail.get("steps", [])]
    print("闭环轨迹:", " → ".join(agents) or "(无)")

    after = call("GET", "/api/knowledge/stats", admin)[1]
    print(f"知识库 docs {docs_before} → {after['docs']}")

    if verdict == "resolved":
        if "deposit" not in agents:
            print("[FAIL] 判定为已解决却没有走沉淀")
            ok = False
        elif after["docs"] <= docs_before:
            print("[FAIL] 沉淀没有新增历史工单经验")
            ok = False
        else:
            print("[PASS] 已解决 → 沉淀为历史工单经验")
    else:
        if "talktrack" not in agents:
            print("[FAIL] 判定为未解决却没有走话术")
            ok = False
        else:
            print("[PASS] 未解决 → 生成话术")
    if agents and agents[-1] != "writeback":
        print("[FAIL] 闭环没有经过回流消费者")
        ok = False
    print("RESULT:", "ALL PASS" if ok else "FAILURE")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
