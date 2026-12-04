# -*- coding: utf-8 -*-
"""P1 · 下载 Qwen2.5-1.5B-Instruct 到本地缓存。

背景（本机实测 2026-11-26）：
    huggingface.co 与 hf-mirror.com 在 TLS 握手阶段就被切断
    （curl: (35) schannel: failed to receive handshake；python: SSL UNEXPECTED_EOF / WinError 10054），
    直连与走 127.0.0.1:7897 代理都不通；modelscope.cn 正常（HTTP 200）。
    所以默认走 ModelScope（魔搭），HF 仅作为可选后端保留。

用法：
    python ml/download_qwen.py                # 默认 modelscope
    python ml/download_qwen.py --source hf    # 走 HF（需 $env:HF_ENDPOINT）
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE = ROOT / "ml" / "models"


def via_hf(repo: str, cache: Path) -> str:
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    from huggingface_hub import snapshot_download

    return snapshot_download(
        repo_id=repo,
        allow_patterns=["*.json", "*.txt", "*.safetensors", "*.model", "*.jinja", "*.py"],
        max_workers=4,
        cache_dir=str(cache),
    )


def via_modelscope(repo: str, cache: Path) -> str:
    from modelscope import snapshot_download

    return snapshot_download(repo, cache_dir=str(cache))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="Qwen/Qwen2.5-1.5B-Instruct")
    ap.add_argument("--source", choices=["auto", "hf", "modelscope"], default="auto")
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    args = ap.parse_args()

    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    print(f"repo={args.repo} source={args.source} cache={cache}", flush=True)
    print(f"HF_ENDPOINT={os.environ.get('HF_ENDPOINT', '(unset)')}", flush=True)

    order = [args.source] if args.source != "auto" else ["hf", "modelscope"]
    last_exc: Exception | None = None
    for src in order:
        t0 = time.time()
        try:
            print(f"=== trying {src} ===", flush=True)
            path = via_hf(args.repo, cache) if src == "hf" else via_modelscope(args.repo, cache)
            size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)
            dt = time.time() - t0
            print(f"OK source={src} path={path}", flush=True)
            print(f"OK size={size/1e6:.1f}MB elapsed={dt:.1f}s", flush=True)
            print("LOCAL_DIR=" + str(path), flush=True)
            return 0
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            print(f"FAILED source={src} {type(exc).__name__}: {str(exc)[:400]}", flush=True)
    print(f"ALL SOURCES FAILED: {type(last_exc).__name__}: {str(last_exc)[:400]}", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
