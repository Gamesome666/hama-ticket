"""DPO 偏好对齐：宁可转人工，不许误导用户。

样本来自客服的「采纳 / 驳回」——同一个工单，采纳的结论进 chosen，被驳回的进 rejected。
训练目标不是「更像标准答案」，而是「在两者之间，永远偏向不误导的那一侧」。

用法：
    python ml/train_dpo.py --dry-run
    python ml/train_dpo.py --model Qwen/Qwen2.5-1.5B-Instruct --init ml/output/sft-lora --beta 0.1
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DATASET = ROOT / "ml" / "output" / "dataset"


def load_rows(split: str) -> list[dict]:
    path = DATASET / f"dpo_{split}.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def dry_run() -> int:
    train, val = load_rows("train"), load_rows("val")
    groups_train = {r.get("group") for r in train}
    groups_val = {r.get("group") for r in val}
    leak = groups_train & groups_val
    identical = [r for r in train if r.get("chosen", "").strip() == r.get("rejected", "").strip()]
    summary = {
        "train": len(train),
        "val": len(val),
        "leaked_groups": sorted(g for g in leak if g),
        "chosen_eq_rejected": len(identical),
        "sample": train[0] if train else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2)[:1800])
    if leak or identical:
        print("数据有问题：同源泄漏或 chosen==rejected 的无效对")
        return 1
    if not train:
        print("没有偏好样本，先在系统里采纳/驳回若干工单后跑 python ml/export_dataset.py")
        return 1
    return 0


def train(model: str, init: str, beta: float, epochs: int, out: Path) -> int:
    import torch
    from datasets import Dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import DPOConfig, DPOTrainer

    train_rows, val_rows = load_rows("train"), load_rows("val")
    if not train_rows:
        print("没有偏好样本")
        return 1

    tokenizer = AutoTokenizer.from_pretrained(model, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float32
    model_obj = AutoModelForCausalLM.from_pretrained(model, trust_remote_code=True, torch_dtype=dtype)
    ref_model = None
    if init:
        # 以 SFT adapter 为初始策略；参考模型保持基座，确保 KL 约束针对「原始模型」
        from peft import PeftModel

        model_obj = PeftModel.from_pretrained(model_obj, init, is_trainable=True)

    lora = LoraConfig(
        r=16, lora_alpha=32, lora_dropout=0.05, bias="none", task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
    )
    cfg = DPOConfig(
        output_dir=str(out),
        num_train_epochs=epochs,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=4,
        learning_rate=5e-5,
        beta=beta,
        logging_steps=5,
        save_strategy="epoch",
        report_to=[],
        max_length=2048,
    )
    trainer = DPOTrainer(
        model=model_obj,
        ref_model=ref_model,
        args=cfg,
        train_dataset=Dataset.from_list(train_rows),
        eval_dataset=Dataset.from_list(val_rows) if val_rows else None,
        processing_class=tokenizer,
        peft_config=None if init else lora,
    )
    trainer.train()
    trainer.save_model(str(out))
    tokenizer.save_pretrained(str(out))
    print(f"DPO adapter 已保存：{out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", default="Qwen/Qwen2.5-1.5B-Instruct")
    ap.add_argument("--init", default="")
    ap.add_argument("--beta", type=float, default=0.1)
    ap.add_argument("--epochs", type=int, default=2)
    ap.add_argument("--out", default=str(ROOT / "ml" / "output" / "dpo-lora"))
    args = ap.parse_args()

    if args.dry_run:
        return dry_run()
    return train(args.model, args.init, args.beta, args.epochs, Path(args.out))


if __name__ == "__main__":
    raise SystemExit(main())
