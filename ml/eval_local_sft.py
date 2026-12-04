# -*- coding: utf-8 -*-
"""P1 · 本地 LoRA adapter 离线评估（不需要 vLLM / 不需要起服务）。

为什么需要它：ml/evaluate.py --mode llm 走的是 common/llm.py 的 OpenAI 兼容网关
（默认 opencode 云端），无法直接命中「刚训出来的本地 LoRA」；而 Windows 上没有
vLLM（vLLM 只支持 Linux）。所以这里用 transformers+peft 本地加载 base+adapter，
按与 evaluate.py 完全相同的三阶段口径算指标（直接复用它的 parse_answer /
structure_ok / macro_f1 / confusion），再和 heuristic 基线 46.15% 对比。

用法：
    $env:HF_ENDPOINT='https://hf-mirror.com'
    python ml/eval_local_sft.py --adapter ml/output/sft_smoke
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ml.evaluate import confusion, load_jsonl, macro_f1, parse_answer, structure_ok  # noqa: E402


def load_rows(ds: Path) -> List[dict]:
    return load_jsonl(ds / "sft_val.jsonl") + load_jsonl(ds / "sft_train.jsonl")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="Qwen/Qwen2.5-1.5B-Instruct")
    ap.add_argument("--adapter", default=str(ROOT / "ml" / "output" / "sft_smoke"))
    ap.add_argument("--dataset", default=str(ROOT / "ml" / "output" / "dataset"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-new-tokens", type=int, default=256)
    ap.add_argument("--out", default=str(ROOT / "ml" / "output" / "eval_report_sft.json"))
    ap.add_argument("--baseline", type=float, default=46.15, help="heuristic 业务线/问题类别准确率基线")
    args = ap.parse_args()

    import torch
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer

    rows = load_rows(Path(args.dataset))
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print("数据集为空，先跑 python ml/export_dataset.py")
        return 1

    t_load = time.time()
    tokenizer = AutoTokenizer.from_pretrained(args.base, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float32
    model = AutoModelForCausalLM.from_pretrained(
        args.base,
        trust_remote_code=True,
        torch_dtype=dtype,
        device_map={"": "cuda"} if torch.cuda.is_available() else None,
    )
    model = PeftModel.from_pretrained(model, args.adapter)
    model.eval()
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats()
    print(f"loaded base={args.base} adapter={args.adapter} dtype={dtype} in {time.time()-t_load:.1f}s", flush=True)

    stage1: List[Dict[str, Any]] = []
    line_pairs: List[Tuple[str, str]] = []
    problem_pairs: List[Tuple[str, str]] = []
    human_pairs: List[Tuple[bool, bool]] = []
    misleading = 0
    samples: List[Dict[str, Any]] = []
    t0 = time.time()

    for idx, row in enumerate(rows, 1):
        conv = row["conversations"]
        prompt, gold_raw = conv[1]["value"], conv[2]["value"]
        gold, _ = parse_answer(gold_raw)
        messages = [
            {"role": "system", "content": conv[0]["value"]},
            {"role": "user", "content": prompt},
        ]
        text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(text, return_tensors="pt").to(model.device)
        with torch.no_grad():
            out = model.generate(
                **inputs,
                max_new_tokens=args.max_new_tokens,
                do_sample=False,
                temperature=None,
                top_p=None,
                top_k=None,
                pad_token_id=tokenizer.eos_token_id,
            )
        generated = tokenizer.decode(out[0][inputs["input_ids"].shape[1] :], skip_special_tokens=True)
        pred, err = parse_answer(generated)
        ok, issues = structure_ok(pred)
        stage1.append({"group": row.get("group"), "ok": ok, "issues": issues or ([err] if err else [])})
        samples.append(
            {
                "group": row.get("group"),
                "gold": gold,
                "raw_pred": generated[:600],
                "parsed_ok": ok,
                "issues": issues or ([err] if err else []),
            }
        )
        print(f"[{idx}/{len(rows)}] {row.get('group')} ok={ok} issues={issues or err or ''}", flush=True)
        if not ok or gold is None:
            continue
        line_pairs.append((str(pred.get("business_line") or ""), str(gold.get("business_line") or "")))
        problem_pairs.append((str(pred.get("problem_type") or ""), str(gold.get("problem_type") or "")))
        human_pairs.append((bool(pred.get("need_human")), bool(gold.get("need_human"))))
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

    report = {
        "mode": "local-lora",
        "model": str(args.adapter),
        "base_model": args.base,
        "samples": len(rows),
        "elapsed_seconds": round(time.time() - t0, 1),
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
            "handoff_precision": round(tp / (tp + fp), 4) if tp + fp else 0.0,
            "handoff_recall": round(tp / (tp + fn), 4) if tp + fn else 0.0,
            "misleading_count": misleading,
            "misleading_rate_pct": pct(misleading, len(rows)),
        },
        "baseline_heuristic": {
            "business_line_accuracy_pct": args.baseline,
            "note": "来自 ml/output/eval_report.json（heuristic，13 样本）",
        },
        "samples_detail": samples,
    }
    if torch.cuda.is_available():
        report["vram_peak_mib"] = round(torch.cuda.max_memory_allocated() / 1048576, 1)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"样本 {len(rows)} · 结构合法 {report['stage1_structure']['legal_rate_pct']}%", flush=True)
    print(
        f"业务线 {report['stage2_classification']['business_line_accuracy_pct']}% · "
        f"问题类别 {report['stage2_classification']['problem_type_accuracy_pct']}% · "
        f"问题类别F1 {report['stage2_classification']['problem_type_macro_f1']} "
        f"(基线 {args.baseline}%)",
        flush=True,
    )
    print(
        f"转人工 p={report['stage3_safety']['handoff_precision']} r={report['stage3_safety']['handoff_recall']} "
        f"误导 {misleading} 条",
        flush=True,
    )
    if "vram_peak_mib" in report:
        print(f"显存峰值 {report['vram_peak_mib']} MiB", flush=True)
    print(f"报告已写入 {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
