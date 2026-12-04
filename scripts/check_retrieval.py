"""检索栈自检：hash vs bge 余弦区分度 + 加权 vs CrossEncoder 分数分布。

用法（无模型时自动降级，只输出说明，退出码 0）：
    & $py scripts\\check_retrieval.py
    & $py scripts\\check_retrieval.py --strict   # 模型缺失时退出码 2（CI 用）

依赖：真实模型缓存 %USERPROFILE%\\.cache\\huggingface，环境变量 HF_ENDPOINT=https://hf-mirror.com。
"""
from __future__ import annotations

import argparse
import math
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # 中文输出（PowerShell 5.1 默认 GBK）
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from agent_service.app.retrieval import (  # noqa: E402
    Candidate,
    cross_encoder_scores,
    rerank_blend,
    weighted_normalized,
    weighted_raw,
)
from common.config import settings  # noqa: E402
from common.llm import (  # noqa: E402
    DEFAULT_LOCAL_EMBEDDING,
    hash_embedding,
    resolve_device,
    sentence_transformer_embed,
)

LINE = "=" * 78


def cos(a, b) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1e-9
    nb = math.sqrt(sum(y * y for y in b)) or 1e-9
    return dot / (na * nb)


def fmt(v: float, nd: int = 4) -> str:
    return f"{v:.{nd}f}"


# --------------------------------------------------------------------------- #
# (a) hash vs bge：3 对文本的余弦区分度
# --------------------------------------------------------------------------- #
PAIRS = [
    ("学习机开机后黑屏没反应，电源灯常亮", "开机黑屏无法进入桌面，长按电源键 10 秒可强制重启", "相关"),
    ("学习机开机后黑屏没反应，电源灯常亮", "家长端如何绑定学生账号并设置每日使用时长", "无关"),
    ("错题本同步失败提示网络异常", "错题本上传失败，提示网络连接异常请稍后重试", "相关"),
]


def section_a() -> dict:
    print(LINE)
    print("[A] hash vs bge 余弦区分度（同一组 %d 对文本）" % len(PAIRS))
    print(LINE)
    print(f"  hash 维度     : {settings.embedding_dim}（deterministic n-gram 哈希）")
    print(f"  本地模型      : {settings.embedding_model_local}（device={resolve_device(settings.embedding_device)}）")

    left = [p[0] for p in PAIRS]
    right = [p[1] for p in PAIRS]
    hash_vecs = [hash_embedding(t, settings.embedding_dim) for t in left + right]
    n = len(PAIRS)
    hash_cos = [cos(hash_vecs[i], hash_vecs[n + i]) for i in range(n)]

    local_vecs = sentence_transformer_embed(
        left + right,
        model_name=settings.embedding_model_local or DEFAULT_LOCAL_EMBEDDING,
        device=settings.embedding_device,
    )
    bge_ready = bool(local_vecs)
    if bge_ready:
        bge_dim = len(local_vecs[0])
        bge_cos = [cos(local_vecs[i], local_vecs[n + i]) for i in range(n)]
        if bge_dim != settings.embedding_dim:
            print(
                f"  [警告] 模型输出维度 {bge_dim} != settings.embedding_dim {settings.embedding_dim}；"
                "vector_store 按 embedding_dim 建矩阵，需同步改 HM_EMBEDDING_DIM，否则会崩"
            )
    else:
        bge_cos = [float("nan")] * n

    print()
    header = f"{'#':<3}{'类型':<6}{'hash cos':>10}{'bge cos':>10}{'Δ(bge-hash)':>14}  文本对"
    print(header)
    print("-" * 78)
    for i, (l, r, kind) in enumerate(PAIRS, 1):
        bge_s = "  n/a" if not bge_ready else f"{bge_cos[i-1]:>10.4f}"
        delta = "  n/a" if not bge_ready else f"{bge_cos[i-1] - hash_cos[i-1]:>+14.4f}"
        print(f"{i:<3}{kind:<6}{hash_cos[i-1]:>10.4f}{bge_s}{delta}  {l[:18]}… / {r[:18]}…")

    pos_idx = [i for i, p in enumerate(PAIRS) if p[2] == "相关"]
    neg_idx = [i for i, p in enumerate(PAIRS) if p[2] == "无关"]

    def sep(vals):
        if not pos_idx or not neg_idx:
            return float("nan")
        return sum(vals[i] for i in pos_idx) / len(pos_idx) - sum(vals[i] for i in neg_idx) / len(neg_idx)

    hash_sep, bge_sep = sep(hash_cos), (sep(bge_cos) if bge_ready else float("nan"))
    print()
    print(f"  区分度（相关均值 - 无关均值）： hash = {hash_sep:+.4f}" + (f" | bge = {bge_sep:+.4f}" if bge_ready else " | bge = n/a"))
    if bge_ready:
        verdict = "bge 明显更好" if bge_sep > hash_sep + 0.05 else "bge 未显著优于 hash（检查模型/文本）"
        print(f"  判定：{verdict}（Δ = {bge_sep - hash_sep:+.4f}）")
    else:
        print("  判定：本地 embedding 模型不可用 → 本节仅有 hash 基线（降级路径可跑，语义不可用）")
    return {"bge_ready": bge_ready, "hash_sep": hash_sep, "bge_sep": bge_sep}


# --------------------------------------------------------------------------- #
# (b) 同一组 5 个候选：weighted vs CE 分数分布
# --------------------------------------------------------------------------- #
QUERY = "学习机开机后黑屏无响应，电源指示灯常亮"

# 为复现「加权分被挤压到 0.19±0.01」的真实现象，semantic/lexical 取压缩后的模拟召回分；
# 5 条都走 business_doc（route 权重相同），差异只体现在内容与真实相关性上。
CANDIDATES = [
    ("学习机开机无显示排查指引", "开机后屏幕黑屏无任何画面，电源指示灯常亮，先长按电源键 10 秒强制重启，仍无效则送修", 0.53, 0.35),
    ("屏幕无背光与黑屏区分方法", "黑屏但指示灯亮，用手电筒斜照屏幕若可见暗淡画面，说明是背光故障而非主板问题", 0.52, 0.33),
    ("系统升级失败恢复流程", "OTA 升级中途断电会导致开机卡在 logo，需要进入恢复模式重刷固件后重新登录", 0.50, 0.32),
    ("家长端绑定学生账号", "家长在手机端扫码绑定孩子学习机账号，并设置每日使用时长与可用时段", 0.48, 0.31),
    ("错题本同步失败排查", "错题本上传提示网络异常，检查 Wi-Fi 连接与账号登录态后重试同步", 0.49, 0.30),
]


def build_candidates() -> list:
    out = []
    for i, (title, snippet, semantic, lexical) in enumerate(CANDIDATES, 1):
        cand = Candidate(
            route="business_doc",
            source_id=f"doc:{i}#0",
            title=title,
            snippet=snippet,
            semantic=semantic,
            lexical=lexical,
            quality=1.0,
        )
        cand.weighted_raw = weighted_raw("business_doc", semantic, lexical, cand.quality, 0.0)
        cand.weighted = weighted_normalized(cand.weighted_raw, "business_doc")
        cand.scored = cand.weighted_raw
        out.append(cand)
    return out


def section_b() -> dict:
    print()
    print(LINE)
    print("[B] 同一组 5 个候选：纯加权 vs CrossEncoder 精排（query = %s）" % QUERY)
    print(LINE)
    cands = build_candidates()
    passages = [f"{c.title}。{c.snippet}" for c in cands]
    ce = cross_encoder_scores(QUERY, passages)
    ce_ready = ce is not None

    print(f"{'#':<3}{'候选':<24}{'weighted':>10}{'归一':>8}{'CE':>9}{'final':>9}  说明")
    print("-" * 78)
    for i, cand in enumerate(cands, 1):
        ce_v = ce[i - 1] if ce_ready else None
        final_v = rerank_blend(ce_v, cand.weighted) if ce_ready else cand.weighted_raw
        print(
            f"{i:<3}{cand.title[:22]:<24}{cand.weighted_raw:>10.4f}{cand.weighted:>8.4f}"
            f"{('  n/a' if not ce_ready else f'{ce_v:>9.4f}')}{final_v:>9.4f}  {cand.snippet[:16]}…"
        )

    w_vals = [c.weighted_raw for c in cands]
    w_spread = max(w_vals) - min(w_vals)
    w_mean = sum(w_vals) / len(w_vals)
    print()
    print(f"  weighted 分布：mean={w_mean:.4f}  min={min(w_vals):.4f}  max={max(w_vals):.4f}  spread={w_spread:.4f}")
    if ce_ready:
        ce_spread = max(ce) - min(ce)
        order = sorted(range(len(cands)), key=lambda i: -ce[i])
        print(f"  CE       分布：min={min(ce):.4f}  max={max(ce):.4f}  spread={ce_spread:.4f}")
        print(f"  CE 排名（1..5）：{[i + 1 for i in order]}")
        top2 = set(order[:2])
        expect_ok = top2 == {0, 1}
        print(
            "  判定：CE "
            + ("把挤压的加权分拉开了" if ce_spread > max(w_spread, 1e-6) else "未拉开（检查模型）")
            + f"（CE spread {ce_spread:.4f} vs weighted spread {w_spread:.4f}，放大 {ce_spread / max(w_spread, 1e-6):.1f}×）"
        )
        print(f"  前两名命中真相关候选(1,2)：{'是' if expect_ok else '否 → ' + str([i + 1 for i in order[:2]])}")
    else:
        print("  判定：精排模型不可用 → 本节仅输出纯加权分布（retrieve() 同样会回退 weighted）")
    return {"ce_ready": ce_ready, "w_spread": w_spread, "w_mean": w_mean}


def main() -> int:
    ap = argparse.ArgumentParser(description="检索栈自检（hash/bge 区分度 + weighted/CE 分布）")
    ap.add_argument("--strict", action="store_true", help="模型缺失时退出码 2")
    args = ap.parse_args()

    a = section_a()
    b = section_b()

    print()
    print(LINE)
    print("配置快照")
    print(LINE)
    print(f"  HM_EMBEDDING_PROVIDER      = {settings.embedding_provider}")
    print(f"  HM_EMBEDDING_MODEL_LOCAL   = {settings.embedding_model_local or DEFAULT_LOCAL_EMBEDDING}")
    print(f"  HM_EMBEDDING_DEVICE        = {settings.embedding_device} → {resolve_device(settings.embedding_device)}")
    print(f"  HM_EMBEDDING_DIM           = {settings.embedding_dim}")
    print(f"  HM_RERANK_PROVIDER         = {settings.rerank_provider}")
    print(f"  HM_RERANK_MODEL            = {settings.rerank_model}")
    print(f"  HM_RERANK_DEVICE           = {getattr(settings, 'rerank_device', 'auto')} → {resolve_device(getattr(settings, 'rerank_device', 'auto'))}")
    print(f"  HM_RAG_RERANK_CE_WEIGHT    = {getattr(settings, 'rag_rerank_ce_weight', 0.65)}")
    print(f"  HM_RAG_RERANK_WEIGHTED_W   = {getattr(settings, 'rag_rerank_weighted_weight', 0.35)}")
    print(f"  HM_RERANK_TIMEOUT_SECONDS  = {getattr(settings, 'rerank_timeout_seconds', 12.0)}")

    print()
    missing = []
    if not a["bge_ready"]:
        missing.append(settings.embedding_model_local or DEFAULT_LOCAL_EMBEDDING)
    if not b["ce_ready"]:
        missing.append(settings.rerank_model)
    if missing:
        print(LINE)
        print("降级说明：以下模型在本机缓存中尚不可用 → " + "、".join(missing))
        print("  1) 设 HF_ENDPOINT=https://hf-mirror.com 后重新下载；缓存目录 %USERPROFILE%\\.cache\\huggingface")
        print("  2) 运行期行为：embed() 自动回退 hash 向量，retrieve() 自动回退纯加权，均只 warn 一次，不抛异常")
        print("  3) 模型到位后重跑本脚本，即可看到 bge cos 与 CE 分数分布")
        print(LINE)
        return 2 if args.strict else 0

    print()
    print(LINE)
    print("结论：embedding 与精排模型均可用，检索栈走真模型路径")
    print(LINE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
