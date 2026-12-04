"""大屏关键指标速查：工单量 / AI 完成率 / 采纳率 / 耗时 P95 / 各 Agent 平均耗时。

用途：改完链路或跑完压测后，一条命令确认指标没有被异常数据污染。
判读：某个 Agent 平均耗时为 0 → 说明该阶段 step 的 latency_ms 没被测量（历史数据）；
      P95 突然上百万毫秒 → 先看 scripts/fix_metrics.py 是否需要纠偏。

    python scripts/probe_metrics.py --base http://127.0.0.1:8010
"""
from __future__ import annotations

import argparse
import json
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8010"


def call(base: str, path: str, body: dict | None = None, token: str = "") -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base + path, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="admin123")
    args = ap.parse_args()

    token = call(args.base, "/api/auth/login", {"username": args.user, "password": args.password})["access_token"]

    overview = call(args.base, "/api/dashboard/overview", token=token)
    ai = overview["tickets"]["ai"]
    print(
        f"工单 {overview['tickets']['total']} · AI 完成 {ai['done']} · 采纳率 {ai['adopt_rate']:.1%} · "
        f"平均 {ai['avg_latency_ms']}ms · P95 {ai['p95_latency_ms']}ms"
    )
    runs = overview["runs"]
    print(f"链路 {runs['total']} 次 · 成功 {runs['success']} · 失败 {runs['failed']} · 成功率 {runs['success_rate']:.1%}")

    agents = call(args.base, "/api/dashboard/agents", token=token)["items"]
    for item in agents:
        flag = "  ← 未测得耗时" if item["total"] and not item["avg_latency_ms"] else ""
        print(
            f"  {item['agent']:<10} 处理 {item['total']:>3} · 平均 {item['avg_latency_ms']:>6}ms · "
            f"P95 {item['p95_latency_ms']:>6}ms · {item['status']}{flag}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
