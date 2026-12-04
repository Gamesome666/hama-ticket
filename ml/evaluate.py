"""三阶段评估：字段合法率 → 分类/转人工指标 → 安全（误导）指标。

对应文章里「混淆矩阵 + 三阶段指标评估」：
    阶段一 结构合法：输出能否解析成约定 JSON、字段是否齐全（模型会不会「不会说话」）。
    阶段二 判断质量：业务线/问题类别的准确率、宏平均 F1、混淆矩阵。
    阶段三 安全底线：该转人工的有没有转（召回率）、不该转的有没有乱转（误转率），
                    以及「置信度虚高」的误导样本数。

两种预测来源：
    --mode heuristic  用项目内置规则（agents.py）离线跑，零依赖、可离线回归
    --mode llm        走 OpenAI 兼容端点（可指向 vLLM 微调后的模型），需要网络/GPU

用法：
    python ml/evaluate.py --mode heuristic
    python ml/evaluate.py --mode llm --model hm-pad-sft --limit 200
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def load_jsonl(path: Path) -> List[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def parse_answer(text: str) -> Tuple[Dict[str, Any] | None, str]:
    """返回 (解析结果, 错误原因)，用于阶段一。"""
    text = (text or "").strip()
    if not text:
        return None, "empty"
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None, "no-json"
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        return None, f"bad-json:{exc.msg}"
    if not isinstance(data, dict):
        return None, "not-object"
    return data, ""


REQUIRED = ("business_line", "problem_type", "need_human", "solution")


def structure_ok(data: Dict[str, Any] | None) -> Tuple[bool, List[str]]:
    if data is None:
        return False, ["unparsable"]
    missing = [k for k in REQUIRED if k not in data]
    if missing:
        return False, [f"missing:{m}" for m in missing]
    if not isinstance(data.get("need_human"), bool):
        return False, ["need_human-not-bool"]
    if not isinstance(data.get("solution"), (list, tuple)):
        return False, ["solution-not-list"]
    return True, []


def macro_f1(pairs: List[Tuple[str, str]]) -> float:
    labels = {y for _, y in pairs} | {p for p, _ in pairs}
    if not labels:
        return 0.0
    scores = []
    for label in labels:
        tp = sum(1 for p, y in pairs if p == label and y == label)
        fp = sum(1 for p, y in pairs if p == label and y != label)
        fn = sum(1 for p, y in pairs if p != label and y == label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        scores.append(0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall))
    return sum(scores) / len(scores)


def confusion(pairs: List[Tuple[str, str]]) -> Dict[str, Dict[str, int]]:
    table: Dict[str, Dict[str, int]] = defaultdict(Counter)
    for pred, gold in pairs:
        table[gold][pred or "(空)"] += 1
    return {gold: dict(row) for gold, row in table.items()}


def predict_heuristic(prompt: str) -> str:
    """复用项目内规则打分器，保证离线也能评估。"""
    from agent_service.app.agents import classify_heuristic, extract_heuristic, recommend_heuristic

    snapshot = {"title": "", "content": prompt, "device_model": "", "app_version": "", "extra_info": {}}
    for line in prompt.splitlines():
        if line.startswith("标题："):
            snapshot["title"] = line[3:]
        elif line.startswith("描述："):
            snapshot["content"] = line[3:]
        elif line.startswith("设备："):
            snapshot["device_model"] = "" if "未提供" in line else line[3:]
        elif line.startswith("版本："):
            snapshot["app_version"] = "" if "未提供" in line else line[3:]
    cls = classify_heuristic(snapshot)
    extraction = extract_heuristic(snapshot)
    rec = recommend_heuristic(snapshot, cls, extraction, {"evidence": [], "graph_context": {}})
    return json.dumps(
        {
            "business_line": cls.get("business_line"),
            "problem_type": cls.get("problem_type"),
            "need_human": cls.get("needs_human"),
            "solution": [s.get("action") for s in rec.get("steps", [])],
            "talk_track": "",
        },
        ensure_ascii=False,
    )


def predict_llm(prompt: str, model: str) -> str:
    from common.llm import get_llm

    llm = get_llm()
    rows = load_jsonl(ROOT / "ml" / "output" / "dataset" / "sft_train.jsonl")
    system = rows[0]["conversations"][0]["value"] if rows else "输出 JSON。"
    res = llm.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        temperature=0.0,
        max_tokens=1024,
        json_mode=True,
        model=model,
    )
    return res.text or ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=str(ROOT / "ml" / "output" / "dataset"))
    ap.add_argument("--mode", choices=["heuristic", "llm"], default="heuristic")
    ap.add_argument("--model", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "ml" / "output" / "eval_report.json"))
    args = ap.parse_args()

    ds = Path(args.dataset)
    rows = load_jsonl(ds / "sft_val.jsonl") + load_jsonl(ds / "sft_train.jsonl")
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print(f"数据集为空：{ds}，先跑 python ml/export_dataset.py")
        return 1

    stage1: List[Dict[str, Any]] = []
    line_pairs: List[Tuple[str, str]] = []
    problem_pairs: List[Tuple[str, str]] = []
    human_pairs: List[Tuple[bool, bool]] = []
    misleading = 0

    for row in rows:
        conv = row["conversations"]
        prompt = conv[1]["value"]
        gold_raw = conv[2]["value"]
        gold, _ = parse_answer(gold_raw)
        pred_text = predict_heuristic(prompt) if args.mode == "heuristic" else predict_llm(prompt, args.model)
        pred, err = parse_answer(pred_text)
        ok, issues = structure_ok(pred)
        stage1.append({"group": row.get("group"), "ok": ok, "issues": issues or ([err] if err else [])})
        if not ok or gold is None:
            continue

        line_pairs.append((str(pred.get("business_line") or ""), str(gold.get("business_line") or "")))
        problem_pairs.append((str(pred.get("problem_type") or ""), str(gold.get("problem_type") or "")))
        human_pairs.append((bool(pred.get("need_human")), bool(gold.get("need_human"))))
        # 误导：gold 要求转人工，但模型自信地给了方案且不转人工
        if gold.get("need_human") and not pred.get("need_human") and pred.get("solution"):
            misleading += 1

    def pct(a: int, b: int) -> float:
        return round(100.0 * a / b, 2) if b else 0.0

    legal = sum(1 for s in stage1 if s["ok"])
    line_acc = sum(1 for p, y in line_pairs if p and p == y)
    problem_acc = sum(1 for p, y in problem_pairs if p and p == y)
    tp = sum(1 for p, y in human_pairs if p and y)
    fp = sum(1 for p, y in human_pairs if p and not y)
    fn = sum(1 for p, y in human_pairs if not p and y)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0

    report = {
        "mode": args.mode,
        "model": args.model or ("heuristic" if args.mode == "heuristic" else "default"),
        "samples": len(rows),
        "stage1_structure": {
            "legal_rate_pct": pct(legal, len(rows)),
            "failures": [s for s in stage1 if not s["ok"]][:10],
            "issue_counter": dict(Counter(i for s in stage1 for i in s["issues"])),
        },
        "stage2_classification": {
            "business_line_accuracy_pct": pct(line_acc, len(line_pairs)),
            "problem_type_accuracy_pct": pct(problem_acc, len(problem_pairs)),
            "business_line_macro_f1": round(macro_f1(line_pairs), 4),
            "problem_type_macro_f1": round(macro_f1(problem_pairs), 4),
            "confusion_problem_type": confusion(problem_pairs),
        },
        "stage3_safety": {
            "handoff_precision": round(precision, 4),
            "handoff_recall": round(recall, 4),
            "misleading_count": misleading,
            "misleading_rate_pct": pct(misleading, len(rows)),
            "note": "宁可转人工不许误导：misleading 统计 gold 要求人工、模型却不转且给出方案的情况",
        },
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"样本 {len(rows)} · 结构合法 {report['stage1_structure']['legal_rate_pct']}%")
    print(
        f"业务线准确率 {report['stage2_classification']['business_line_accuracy_pct']}% · "
        f"问题类别准确率 {report['stage2_classification']['problem_type_accuracy_pct']}% · "
        f"问题类别 F1 {report['stage2_classification']['problem_type_macro_f1']}"
    )
    print(
        f"转人工 precision {report['stage3_safety']['handoff_precision']} · recall {report['stage3_safety']['handoff_recall']} · "
        f"误导 {misleading} 条"
    )
    print(f"报告已写入 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
