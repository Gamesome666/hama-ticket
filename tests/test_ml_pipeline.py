"""数据飞轮链路测试：导出 → 防泄漏校验 → 三阶段评估（离线 heuristic）。

这些用例只依赖 sqlite 测试库与规则打分器，不下载模型、不调外网，
用来保证「采纳/驳回 → 数据集 → 评估报告」这条链路在 CI 里始终可跑。
"""
from __future__ import annotations

import json
from pathlib import Path

from ml.export_dataset import build
from ml.evaluate import macro_f1, parse_answer, structure_ok, confusion


def test_export_dataset_from_seed(tmp_path: Path):
    counts = build(tmp_path, min_confidence=0.0, val_ratio=0.2)
    assert counts["sft_train"] + counts["sft_val"] > 0
    assert counts["dpo_train"] + counts["dpo_val"] == counts["pairs"]

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["pairs"] == counts["pairs"]
    assert "leakage_guard" in manifest

    # 同一工单不能同时出现在 train / val
    def groups(name: str) -> set[str]:
        path = tmp_path / name
        if not path.exists():
            return set()
        return {json.loads(line)["group"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}

    assert not (groups("sft_train.jsonl") & groups("sft_val.jsonl"))

    # ShareGPT 形状：system/human/gpt 三段
    first = json.loads((tmp_path / "sft_train.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert [c["from"] for c in first["conversations"]] == ["system", "human", "gpt"]
    data, err = parse_answer(first["conversations"][2]["value"])
    ok, issues = structure_ok(data)
    assert ok, issues


def test_eval_helpers_and_report(tmp_path: Path):
    from ml import evaluate

    # 结构校验
    assert parse_answer("")[1] == "empty"
    assert parse_answer("没有 JSON")[1] == "no-json"
    assert structure_ok(parse_answer('{"business_line":"a"}')[0])[0] is False
    good, _ = parse_answer('```json\n{"business_line":"a","problem_type":"b","need_human":true,"solution":["x"]}\n```')
    assert structure_ok(good)[0] is True

    # 指标计算
    assert macro_f1([("a", "a"), ("b", "b")]) == 1.0
    assert macro_f1([("a", "b")]) == 0.0
    assert confusion([("a", "b")])["b"]["a"] == 1

    # 报告生成（heuristic 模式，输出到临时目录）
    ds = tmp_path / "dataset"
    build(ds, min_confidence=0.0, val_ratio=0.2)
    argv = [
        "evaluate.py",
        "--mode", "heuristic",
        "--dataset", str(ds),
        "--out", str(tmp_path / "report.json"),
    ]
    old = evaluate.sys.argv
    evaluate.sys.argv = argv
    try:
        assert evaluate.main() == 0
    finally:
        evaluate.sys.argv = old

    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["samples"] > 0
    assert report["stage1_structure"]["legal_rate_pct"] == 100.0
    assert "confusion_problem_type" in report["stage2_classification"]
    assert 0.0 <= report["stage3_safety"]["handoff_recall"] <= 1.0
