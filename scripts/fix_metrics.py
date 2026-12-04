"""指标纠偏：清理被进程挂起/中断污染的历史耗时，保证大屏指标可信。

规则（幂等，可反复执行）：
1. AgentStep.latency_ms < 0 或 > 单步上限（默认 600s）→ 截断到上限；
2. AgentRun.latency_ms 用其 steps 之和重算，负值/过大一律以重算值覆盖；
3. Ticket.ai_latency_ms 用该工单最新一次 run 的 steps 之和重算（无 run 时置 0）；
4. 顺带把 AgentMetricSnapshot 清空，等下次聚合重生。

用法：python scripts/fix_metrics.py [--max-step-ms 600000]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from common.db import session_scope  # noqa: E402
from common.models import AgentMetricSnapshot, AgentRun, AgentStep, Ticket  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-step-ms", type=int, default=600_000)
    args = ap.parse_args()

    fixed_step = fixed_run = fixed_ticket = 0
    with session_scope() as db:
        for step in db.execute(select(AgentStep)).scalars():
            ms = int(step.latency_ms or 0)
            if ms < 0 or ms > args.max_step_ms:
                step.latency_ms = max(0, min(ms, args.max_step_ms))
                fixed_step += 1

        for run in db.execute(select(AgentRun)).scalars():
            steps = db.execute(select(AgentStep).where(AgentStep.run_id == run.id)).scalars().all()
            actual = sum(int(s.latency_ms or 0) for s in steps)
            if run.latency_ms is None or run.latency_ms < 0 or run.latency_ms != actual:
                if actual or (run.latency_ms or 0) < 0:
                    run.latency_ms = actual
                    fixed_run += 1

        for ticket in db.execute(select(Ticket)).scalars():
            run = db.execute(
                select(AgentRun).where(AgentRun.ticket_no == ticket.ticket_no).order_by(AgentRun.id.desc())
            ).scalars().first()
            if run is None:
                continue
            steps = db.execute(select(AgentStep).where(AgentStep.run_id == run.id)).scalars().all()
            actual = sum(int(s.latency_ms or 0) for s in steps)
            if int(ticket.ai_latency_ms or 0) != actual and (run.status == "success"):
                ticket.ai_latency_ms = actual
                fixed_ticket += 1

        for row in db.execute(select(AgentMetricSnapshot)).scalars():
            db.delete(row)

    print(f"steps 修正 {fixed_step} · runs 修正 {fixed_run} · tickets 修正 {fixed_ticket} · 指标快照已清空")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
