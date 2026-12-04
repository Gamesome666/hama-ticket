"""SFT + LoRA：把「工单文本 → 标准判断」灌进小模型（对应文章数据飞轮第一步）。

用法：
    # 只校验数据（无 GPU 也能跑，CI 里用这个）
    python ml/train_sft.py --dry-run

    # 真训练（单卡 24G 起步；默认 Qwen2.5-1.5B-Instruct，可换任意 HF 模型）
    python ml/train_sft.py --model Qwen/Qwen2.5-1.5B-Instruct --epochs 3 --out ml/output/sft-lora

数据格式：ml/output/dataset/sft_{train,val}.jsonl（ShareGPT，由 export_dataset.py 产出）。
产物：LoRA adapter 目录，可直接被 vLLM 以 --enable-lora 挂载。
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
    path = DATASET / f"sft_{split}.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def to_messages(row: dict) -> dict:
    conv = row["conversations"]
    return {
        "messages": [
            {"role": "system", "content": conv[0]["value"]},
            {"role": "user", "content": conv[1]["value"]},
            {"role": "assistant", "content": conv[2]["value"]},
        ],
        "group": row.get("group", ""),
    }


def dry_run() -> int:
    train, val = load_rows("train"), load_rows("val")
    groups_train = {r.get("group") for r in train}
    groups_val = {r.get("group") for r in val}
    leak = groups_train & groups_val
    print(json.dumps({
        "train": len(train),
        "val": len(val),
        "leaked_groups": sorted(g for g in leak if g),
        "sample": to_messages(train[0]) if train else None,
    }, ensure_ascii=False, indent=2)[:1800])
    if leak:
        print("检测到同源泄漏：同一工单同时出现在 train/val")
        return 1
    if not train:
        print("没有训练样本，先跑 python ml/export_dataset.py")
        return 1
    return 0


def train(model: str, epochs: int, out: Path, batch: int, lr: float, max_len: int) -> int:
    import torch
    from datasets import Dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import SFTConfig, SFTTrainer

    train = [to_messages(r) for r in load_rows("train")]
    val = [to_messages(r) for r in load_rows("val")]
    if not train:
        print("没有训练样本，先跑 python ml/export_dataset.py")
        return 1

    tokenizer = AutoTokenizer.from_pretrained(model, trust_remote_code=True)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    def render(example):
        text = tokenizer.apply_chat_template(example["messages"], tokenize=False, add_generation_prompt=False)
        return {"text": text}

    ds_train = Dataset.from_list(train).map(render, remove_columns=["messages"])
    ds_val = Dataset.from_list(val).map(render, remove_columns=["messages"]) if val else None

    dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float32
    model_obj = AutoModelForCausalLM.from_pretrained(
        model, trust_remote_code=True, torch_dtype=dtype, device_map="auto" if torch.cuda.is_available() else None
    )
    lora = LoraConfig(
        r=16,
        lora_alpha=32,
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
    )
    cfg = SFTConfig(
        output_dir=str(out),
        num_train_epochs=epochs,
        per_device_train_batch_size=batch,
        gradient_accumulation_steps=4,
        learning_rate=lr,
        logging_steps=5,
        save_strategy="epoch",
        eval_strategy="epoch" if ds_val is not None else "no",
        max_length=max_len,
        dataset_text_field="text",
        report_to=[],
    )
    trainer = SFTTrainer(
        model=model_obj,
        args=cfg,
        train_dataset=ds_train,
        eval_dataset=ds_val,
        peft_config=lora,
        processing_class=tokenizer,
    )
    trainer.train()
    trainer.save_model(str(out))
    tokenizer.save_pretrained(str(out))
    print(f"LoRA adapter 已保存：{out}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--model", default="Qwen/Qwen2.5-1.5B-Instruct")
    ap.add_argument("--epochs", type=int, default=3)
    ap.add_argument("--batch", type=int, default=2)
    ap.add_argument("--lr", type=float, default=2e-4)
    ap.add_argument("--max-len", type=int, default=2048)
    ap.add_argument("--out", default=str(ROOT / "ml" / "output" / "sft-lora"))
    args = ap.parse_args()

    if args.dry_run:
        return dry_run()
    return train(args.model, args.epochs, Path(args.out), args.batch, args.lr, args.max_len)


if __name__ == "__main__":
    raise SystemExit(main())
