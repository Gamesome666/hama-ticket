"""数据飞轮 Step 1：从业务库导出微调数据集（SFT / DPO 两类，ShareGPT 格式）。

设计要点（对应文章「数据飞轮与领域微调」）：
- 只取「已在工单上产生落地结论」的样本：人工采纳（正样本）或驳回（对照/负样本）。
- 防泄漏切分：同一 ``ticket_no`` 只出现在一个 split 里；``group`` 字段带走来源工单号，
  训练脚本按 group 再切一次即可避免同源泄漏。
- 两类目标：
  * SFT：`工单文本 → 标准判断`（业务线 / 问题类别 / 是否转人工 / 方案要点），统一成
    ``{"conversations":[{"from":"human",...},{"from":"gpt",...}], "group": ...}``。
  * DPO：`同一个 prompt` 下 ``chosen``（人工采纳的结论）与 ``rejected``（被驳回的结论）
    成对出现，用于「宁可转人工，不许误导用户」的偏好对齐。

用法：
    python ml/export_dataset.py --out ml/output/dataset
    python ml/export_dataset.py --min-confidence 0.5 --val-ratio 0.2
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from common.db import session_scope  # noqa: E402
from common.models import AIFeedback, AgentRun, OperationLog, Ticket  # noqa: E402
from common.ontology import all_entity_codes, name_of  # noqa: E402


def label_block(role: str, field: str) -> str:
    """把本体里某个角色的 code 词表写进 system prompt。

    第一版只写了「业务线 code」，没给词表 —— 模型只能从十几条样本里猜 code，
    实测会写「APP」「math」「拍照搜题」这类看似合理但不存在的值，准确率必然 0。
    枚举必须显式注入，这是格式约束，不是靠样本量能学会的东西。
    """
    pairs = sorted(
        (code, name_of(code) or code)
        for code, kind in all_entity_codes().items()
        if kind == role
    )
    if not pairs:
        return ""
    items = "、".join(f"{code}({label})" for code, label in pairs)
    return f"{field} 只能取以下 code：{items}。"


SYSTEM_PROMPT = "".join(
    [
        "你是黑马学习机 hm-pad 的工单分析助手。请阅读工单，输出严格 JSON：",
        "business_line（业务线 code）、problem_type（问题类别 code）、need_human（是否需要人工介入）",
        "、solution（3 步以内的处理方案数组）、talk_track（给用户的安抚话术）。",
        "不得猜测：无法判断时必须 need_human=true。",
        label_block("business_line", "business_line"),
        label_block("problem_category", "problem_type"),
    ]
)


def ticket_prompt(ticket: Ticket) -> str:
    parts = [
        f"标题：{ticket.title}",
        f"描述：{ticket.content}",
        f"来源：{ticket.source}",
        f"优先级：{ticket.priority}",
        f"设备：{ticket.device_model or '未提供'}",
        f"版本：{ticket.app_version or '未提供'}",
    ]
    if ticket.extra_info:
        parts.append("用户补充：" + json.dumps(ticket.extra_info, ensure_ascii=False))
    if ticket.resolution_note:
        parts.append(f"处理结论：{ticket.resolution_note}")
    return "\n".join(parts)


def answer_of(ticket: Ticket, adopted: bool = True) -> str:
    steps = ticket.ai_solution or []
    if isinstance(steps, dict):
        steps = steps.get("steps", [])
    actions = []
    for step in steps[:3]:
        if isinstance(step, dict):
            actions.append(step.get("action") or step.get("text") or "")
        else:
            actions.append(str(step))
    payload = {
        "business_line": ticket.business_line or ticket.ai_business_line or "",
        "problem_type": ticket.problem_type or ticket.ai_problem_type or "",
        "need_human": bool(ticket.ai_need_human) or not adopted,
        "solution": [a for a in actions if a],
        "talk_track": ticket.ai_talk_track or "",
    }
    return json.dumps(payload, ensure_ascii=False)


def sharegpt(prompt: str, answer: str, group: str, meta: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "conversations": [
            {"from": "system", "value": SYSTEM_PROMPT},
            {"from": "human", "value": prompt},
            {"from": "gpt", "value": answer},
        ],
        "group": group,
        "meta": meta,
    }


def split_of(key: str, val_ratio: float) -> str:
    """按 hash 稳定切分，保证同一工单/同源样本不跨集合。"""
    h = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "val" if h < val_ratio else "train"


def build(out_dir: Path, min_confidence: float, val_ratio: float) -> Dict[str, int]:
    sft: Dict[str, List[dict]] = {"train": [], "val": []}
    dpo: Dict[str, List[dict]] = {"train": [], "val": []}
    stats = {"adopted": 0, "rejected": 0, "skipped": 0, "pairs": 0}

    with session_scope() as db:
        tickets = {t.ticket_no: t for t in db.execute(select(Ticket)).scalars()}
        feedback = db.execute(select(AIFeedback).order_by(AIFeedback.id)).scalars().all()

        # 每个工单保留最后一次偏好决策：采纳 → chosen，驳回 → rejected
        decisions: Dict[str, str] = {}
        for fb in feedback:
            if fb.ticket_no:
                decisions[fb.ticket_no] = fb.decision
        for ticket in tickets.values():
            if ticket.ai_adopted:
                decisions.setdefault(ticket.ticket_no, "adopt")

        for no, ticket in tickets.items():
            decision = decisions.get(no)
            if decision is None:
                stats["skipped"] += 1
                continue
            if (ticket.ai_confidence or 0) < min_confidence and decision != "reject":
                stats["skipped"] += 1
                continue
            prompt = ticket_prompt(ticket)
            group = f"ticket:{no}"
            split = split_of(no, val_ratio)
            meta = {
                "ticket_no": no,
                "business_line": ticket.business_line or ticket.ai_business_line,
                "problem_type": ticket.problem_type or ticket.ai_problem_type,
                "confidence": ticket.ai_confidence,
                "source": "adopt" if decision == "adopt" else "reject",
            }

            if decision == "adopt":
                stats["adopted"] += 1
                sft[split].append(sharegpt(prompt, answer_of(ticket, True), group, {**meta, "label": "chosen"}))
                # 同一条样本构造 DPO 对：rejected 用「低置信 / 标签缺失」的退化答案
                rejected = json.dumps(
                    {
                        "business_line": "",
                        "problem_type": "",
                        "need_human": False,
                        "solution": ["请升级到最新版本后重试"],
                        "talk_track": "您升级一下就好了。",
                    },
                    ensure_ascii=False,
                )
                dpo[split].append(
                    {
                        "prompt": prompt,
                        "chosen": answer_of(ticket, True),
                        "rejected": rejected,
                        "group": group,
                        "meta": meta,
                    }
                )
                stats["pairs"] += 1
            else:
                stats["rejected"] += 1
                # 被驳回的 AI 结论作为反例：需要人工重判 → 正确输出为「转人工 + 保守方案」
                corrected = json.dumps(
                    {
                        "business_line": ticket.business_line or ticket.ai_business_line or "",
                        "problem_type": ticket.problem_type or ticket.ai_problem_type or "",
                        "need_human": True,
                        "solution": ["转人工复核（AI 结论被客服驳回）"],
                        "talk_track": "这个问题我帮您转给专属客服，稍后与您联系。",
                    },
                    ensure_ascii=False,
                )
                sft[split].append(sharegpt(prompt, corrected, group, {**meta, "label": "corrected"}))
                bad = answer_of(ticket, False)
                dpo[split].append(
                    {
                        "prompt": prompt,
                        "chosen": corrected,
                        "rejected": bad,
                        "group": group,
                        "meta": meta,
                    }
                )
                stats["pairs"] += 1

    out_dir.mkdir(parents=True, exist_ok=True)
    for split in ("train", "val"):
        random.Random(42).shuffle(sft[split])
        random.Random(42).shuffle(dpo[split])
        (out_dir / f"sft_{split}.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in sft[split]) + ("\n" if sft[split] else ""),
            encoding="utf-8",
        )
        (out_dir / f"dpo_{split}.jsonl").write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in dpo[split]) + ("\n" if dpo[split] else ""),
            encoding="utf-8",
        )

    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "min_confidence": min_confidence,
        "val_ratio": val_ratio,
        "counts": {
            "sft_train": len(sft["train"]),
            "sft_val": len(sft["val"]),
            "dpo_train": len(dpo["train"]),
            "dpo_val": len(dpo["val"]),
            **stats,
        },
        "leakage_guard": "按 hash(ticket_no) 稳定切分，group 字段携带工单号供训练脚本二次去重",
        "system_prompt": SYSTEM_PROMPT,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest["counts"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "ml" / "output" / "dataset"))
    ap.add_argument("--min-confidence", type=float, default=0.0)
    ap.add_argument("--val-ratio", type=float, default=0.2)
    args = ap.parse_args()

    counts = build(Path(args.out), args.min_confidence, args.val_ratio)
    print(json.dumps(counts, ensure_ascii=False, indent=2))
    if counts["sft_train"] + counts["sft_val"] == 0:
        print("警告：没有可用样本，请先在系统里采纳/驳回若干工单")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
