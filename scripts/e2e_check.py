"""端到端联调脚本：登录 → 建单 → 等 Agent 链路 → 校验 AI 卡片 → 采纳 → 自动派单。

用法：
    python scripts/e2e_check.py [--base http://127.0.0.1:8010] [--timeout 240]

不依赖第三方库（urllib），可在无网络环境下对本机服务做冒烟验证。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8010"


def call(method: str, path: str, body=None, token: str | None = None, timeout: int = 30):
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:  # pragma: no cover - 调试用
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = raw
        return exc.code, payload


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}{(' · ' + detail) if detail else ''}")
    return ok


def main() -> int:
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--user", default="cs01")
    ap.add_argument("--password", default="cs123456")
    args = ap.parse_args()
    BASE = args.base.rstrip("/")

    failures = 0
    print("1) 健康检查与登录")
    st, health = call("GET", "/api/health")
    failures += not check("服务可用", st == 200 and health.get("status") == "ok",
                          f"agent={health.get('agent', {}).get('ok')} bus={health.get('event_bus', {}).get('mode')}")
    st, login = call("POST", "/api/auth/login", {"username": args.user, "password": args.password})
    failures += not check("客服登录", st == 200, args.user)
    token = (login or {}).get("access_token", "")
    if not token:
        print("登录失败，终止")
        return 1

    print("2) 创建工单（应立刻返回，不等 AI）")
    t0 = time.time()
    st, ticket = call("POST", "/api/tickets", {
        "title": "升级到最新版本后拍照搜题一打开就闪退",
        "content": "设备 hm_pad_x2，系统已升级 v5_5_0，点击拍照搜题后 App 直接闪退回桌面，重启无效，孩子明天要用，比较着急。",
        "source": "app",
        "priority": "high",
        "reporter_name": "张女士",
        "device_model": "hm_pad_x2",
        "app_version": "v5_5_0",
    }, token)
    cost = int((time.time() - t0) * 1000)
    failures += not check("建单返回", st == 200, f"{cost}ms")
    no = (ticket or {}).get("ticket_no", "")
    print(f"     工单号 {no} · 初始 ai_status={(ticket or {}).get('ai_status')}")
    if not no:
        return 1

    print("3) 等待后台 Agent 链路（事件 → 5 Agent → 回流）")
    detail = None
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        st, detail = call("GET", f"/api/tickets/{no}", token=token)
        ai = (detail or {}).get("ai", {})
        status = ai.get("status")
        print(f"     ai={status} chain={ai.get('chain')} conf={ai.get('confidence')}")
        if status in ("done", "failed"):
            break
        time.sleep(3)
    ai = (detail or {}).get("ai", {})
    failures += not check("AI 分析完成", ai.get("status") == "done", f"model={ai.get('model')} {detail.get('ai_latency_ms')}ms")
    failures += not check("业务线分类", bool(ai.get("business_line")), ai.get("business_line_label", ""))
    failures += not check("问题类别分类", bool(ai.get("problem_type")), ai.get("problem_type_label", ""))
    failures += not check("推荐方案非空", bool(ai.get("solution")), f"{len(ai.get('solution') or [])} 步")
    failures += not check("证据链非空", bool(ai.get("evidence")), f"{len(ai.get('evidence') or [])} 条")
    failures += not check("话术非空", bool(ai.get("talk_track")), (ai.get("talk_track") or "")[:40])

    st, tl = call("GET", f"/api/tickets/{no}/timeline", token=token)
    runs = (tl or {}).get("runs", [])
    steps = []
    if runs:
        st2, run_detail = call("GET", f"/api/ai/runs/{runs[0]['id']}", token=token)
        steps = [s.get("agent") for s in (run_detail or {}).get("steps", [])]
    failures += not check("Agent 轨迹", bool(steps), " → ".join(steps))

    print("4) 一键采纳 → 自动派单")
    st, res = call("POST", f"/api/tickets/{no}/adopt", {"note": "按 AI 建议先引导升级"}, token)
    failures += not check("采纳成功", st == 200 and (res or {}).get("ok"), json.dumps(res, ensure_ascii=False)[:120])
    st, detail = call("GET", f"/api/tickets/{no}", token=token)
    failures += not check("AI 分类回填工单", bool(detail.get("business_line")), detail.get("business_line_label", ""))
    failures += not check("已自动派单", bool(detail.get("assignee_id")), f"{detail.get('team')} / {detail.get('assignee_role_label')} / {detail.get('assignee_name')}")
    st, tl = call("GET", f"/api/tickets/{no}/timeline", token=token)
    actions = [l.get("action") for l in (tl or {}).get("logs", [])]
    failures += not check("操作日志含采纳与派单", {"adopt", "assign"} <= set(actions), ",".join(actions))

    print("5) 总览与 Agent 状态")
    st, ov = call("GET", "/api/dashboard/overview", token=token)
    failures += not check("总览可用", st == 200, f"tickets={ov.get('tickets', {}).get('total')} ai_done={ov.get('tickets', {}).get('ai', {}).get('done')}")
    st, ag = call("GET", "/api/dashboard/agents", token=token)
    failures += not check("5+1 Agent 状态", st == 200 and len(ag.get("items", ag if isinstance(ag, list) else [])) >= 6)

    print()
    print("RESULT:", "ALL PASS" if failures == 0 else f"{failures} FAILURE(S)")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
