# -*- coding: utf-8 -*-
"""P1 · 多线程 Range 下载大文件（ModelScope CDN 单连接被限速，需要并发）。

本机实测（2026-11-26）：
  - huggingface.co / hf-mirror.com：TLS 握手阶段被切断（curl 35 schannel），不通。
  - modelscope.cn API + cdn-lfs-cn-1.modelscope.cn：可通，但单连接 ~129 KB/s，
    3.09 GB 单线程要 6+ 小时；因此改用 N 条并发 Range 请求。

用法：
    python ml/fetch_model_http.py --url "<repo api url>&FilePath=model.safetensors" \
        --out ml/models/qwen25-1.5b-instruct/model.safetensors --connections 8
    # 只测速：加 --sample-mb 64
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

CHUNK = 8 * 1024 * 1024


def total_size(url: str) -> int:
    import requests

    with requests.get(url, stream=True, timeout=30, allow_redirects=True) as r:
        r.raise_for_status()
        return int(r.headers["Content-Length"])


def fetch_range(url: str, start: int, end: int, out: Path, retries: int = 6) -> int:
    import requests

    want = end - start + 1
    for attempt in range(1, retries + 1):
        try:
            got = 0
            with requests.get(
                url, headers={"Range": f"bytes={start + got}-{end}"}, stream=True, timeout=60
            ) as r:
                r.raise_for_status()
                with open(out, "r+b") as fh:
                    fh.seek(start + got)
                    for block in r.iter_content(1024 * 1024):
                        if not block:
                            continue
                        fh.write(block)
                        got += len(block)
                        if got >= want:
                            return got
            if got < want:
                print(f"  range {start}-{end} short {got}/{want}, retry {attempt}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  range {start}-{end} error {type(exc).__name__}: {str(exc)[:120]} (retry {attempt})", flush=True)
            time.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"range {start}-{end} failed after {retries} attempts")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--connections", type=int, default=8)
    ap.add_argument("--sample-mb", type=int, default=0, help=">0 只下这么多 MB 做测速")
    ap.add_argument("--repair", default="", help="只补下某个字节区间，格式 START-END（含端点）")
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    if args.repair:
        lo, hi = (int(x) for x in args.repair.split("-"))
        print(f"repair bytes {lo}-{hi} ({(hi-lo+1)/1e6:.1f}MB) -> {out}", flush=True)
        got = fetch_range(args.url, lo, hi, out)
        print(f"REPAIR_DONE wrote={got/1e6:.1f}MB", flush=True)
        return 0

    size = total_size(args.url)
    print(f"total_size={size/1e6:.1f}MB url_ok", flush=True)
    if args.sample_mb:
        size = min(size, args.sample_mb * 1024 * 1024)
        print(f"sample mode: {size/1e6:.1f}MB", flush=True)

    if not out.exists() or out.stat().st_size != size:
        with open(out, "wb") as fh:
            fh.truncate(size)

    n = max(1, args.connections)
    step = max(CHUNK, size // n)
    ranges = [(s, min(s + step - 1, size - 1)) for s in range(0, size, step)]
    print(f"ranges={len(ranges)} connections={n}", flush=True)

    done = {"bytes": 0}
    lock = threading.Lock()
    t0 = time.time()

    def worker(lo: int, hi: int) -> None:
        got = fetch_range(args.url, lo, hi, out)
        with lock:
            done["bytes"] += got

    def reporter() -> None:
        while True:
            time.sleep(10)
            with lock:
                got = done["bytes"]
            dt = time.time() - t0
            print(f"  progress {got/1e6:.1f}/{size/1e6:.1f}MB {got/1e6/max(dt,1e-6):.2f}MB/s", flush=True)
            if got >= size:
                return

    threads = [threading.Thread(target=worker, args=r, daemon=True) for r in ranges]
    watch = threading.Thread(target=reporter, daemon=True)
    watch.start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    dt = time.time() - t0
    got = out.stat().st_size
    print(f"DONE out={out} size={got/1e6:.1f}MB elapsed={dt:.1f}s avg={got/1e6/max(dt,1e-6):.2f}MB/s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
