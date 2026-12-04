"""三路加权混合检索 + CrossEncoder 精排。

流程：Embedding 语义召回 → 精排（CrossEncoder，缺模型回退纯加权） → 交给大模型基于证据生成方案。

分数语义（v2）：
- 纯加权（weighted）：业务文档 0.2 / 用户补充信息 0.5 / 历史工单经验 0.3
  `raw = weight*semantic*0.7 + lexical*0.2 + quality*0.06 + graph_bonus`
- 精排（cross-encoder）：`ce = sigmoid(logit)`，`final = 0.65*ce + 0.35*归一化加权分`
- 任何异常（模型缺失/加载失败/推理异常/超时）都整条回退到纯加权，`retrieve()` 绝不抛异常。
"""
from __future__ import annotations

import concurrent.futures
import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.orm import Session

from agent_service.app.graphrag import get_graph_store
from agent_service.app.vector_store import VectorEntry, get_vector_store
from common.config import settings
from common.llm import (
    CACHE_RETRY_SECONDS,
    allow_local_model_download,
    is_model_cached_locally,
    resolve_device,
)
from common.ontology import name_of

log = logging.getLogger("hm.retrieval")

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fa5]{2,4}")

ROUTE_LABELS = {
    "business_doc": "业务文档",
    "user_supplement": "用户补充信息",
    "history_case": "历史工单经验",
}

# rerank_provider 取值归一：这些走 CrossEncoder
_CE_ALIASES = {"local", "cross-encoder", "cross_encoder", "crossencoder", "ce", "sentence-transformers"}
_WEIGHTED_ALIASES = {"weighted", "off", "none", "hash", ""}


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
_WARNED: set = set()  # 进程内只提示一次的告警键


def _warn_once(key: str, msg: str) -> None:
    """同一个键只 warn 一次，避免每个请求刷屏。"""
    if key in _WARNED:
        return
    _WARNED.add(key)
    log.warning(msg)


@dataclass
class Candidate:
    route: str
    source_id: str
    title: str
    snippet: str
    semantic: float
    lexical: float = 0.0
    quality: float = 1.0
    tags: List[str] = field(default_factory=list)
    scored: float = 0.0        # 最终分（精排分或纯加权分，取决于 provider）
    weighted: float = 0.0      # 归一化后的加权分 [0,1]
    weighted_raw: float = 0.0  # 原始加权分（= 旧版公式结果）
    ce: Optional[float] = None  # CrossEncoder 分（sigmoid 后），未精排时为 None

    def as_evidence(self) -> Dict[str, Any]:
        return {
            "source_type": self.route,
            "source_type_label": ROUTE_LABELS.get(self.route, self.route),
            "source_id": self.source_id,
            "title": self.title,
            "snippet": self.snippet[:220],
            "score": round(self.scored, 4),
        }


def tokens(text: str) -> set:
    return {t.lower() for t in _TOKEN_RE.findall(text or "") if len(t) > 1}


def lexical_overlap(query: str, text: str) -> float:
    q, d = tokens(query), tokens(text)
    if not q or not d:
        return 0.0
    return len(q & d) / len(q)


def weighted_raw(
    route: str,
    semantic: float,
    lexical: float,
    quality: float,
    graph_bonus: float = 0.0,
    weights: Optional[Dict[str, float]] = None,
) -> float:
    """旧版纯加权公式（保持数值不变，便于对照与降级）。"""
    w = (weights or settings.rag_weights).get(route, 0.3)
    return w * semantic * 0.7 + lexical * 0.2 + quality * 0.06 + graph_bonus


def weighted_ceiling(route: str, weights: Optional[Dict[str, float]] = None) -> float:
    """该路加权分的理论上限，用来把 raw 归一化到 [0,1]（避免组内 min-max 的相对化）。"""
    w = (weights or settings.rag_weights).get(route, 0.3)
    ceiling = w * 0.7 + 0.2 + 0.06 + 0.05  # semantic/lexical/quality/graph 都取满
    return max(ceiling, 1e-6)


def weighted_normalized(raw: float, route: str, weights: Optional[Dict[str, float]] = None) -> float:
    return min(max(raw / weighted_ceiling(route, weights), 0.0), 1.0)


def rerank_blend(ce: float, weighted_norm: float) -> float:
    """最终分 = 0.65 * 精排分 + 0.35 * 归一化加权分。"""
    ce_w = float(getattr(settings, "rag_rerank_ce_weight", 0.65))
    w_w = float(getattr(settings, "rag_rerank_weighted_weight", 0.35))
    total = ce_w + w_w or 1.0
    return (ce_w * ce + w_w * weighted_norm) / total


def _sigmoid(values: Sequence[float]) -> List[float]:
    out: List[float] = []
    for v in values:
        try:
            out.append(1.0 / (1.0 + math.exp(-float(v))))
        except OverflowError:  # 极端 logit
            out.append(0.0 if float(v) < 0 else 1.0)
    return out


# --------------------------------------------------------------------------- #
# CrossEncoder 精排（本地模型，按 (model, device) 缓存单例）
# --------------------------------------------------------------------------- #
_CE_MODELS: Dict[tuple, Any] = {}
_CE_FAILED: Dict[tuple, tuple] = {}  # (model, device) → (失败时间, 原因)
_CE_POOL: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _ce_mark_failed(key: tuple, reason: str) -> None:
    """记录失败原因（key → (时间, 原因)）。必须用 dict，不要写成 set.add。"""
    _CE_FAILED[key] = (time.time(), reason)


def _ce_blocked(key: tuple) -> bool:
    """失败过就短路；「缓存没下完 / 权重是半截文件」允许冷却后自动重试（模型下完不必重启进程）。"""
    rec = _CE_FAILED.get(key)
    if not rec:
        return False
    ts, reason = rec
    if reason in {"cache-missing", "load-failed"} and time.time() - ts >= CACHE_RETRY_SECONDS:
        _CE_FAILED.pop(key, None)
        return False
    return True


def _ce_pool() -> concurrent.futures.ThreadPoolExecutor:
    global _CE_POOL
    if _CE_POOL is None:
        _CE_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ce-rerank")
    return _CE_POOL


def load_cross_encoder(model_name: str, device: str = "auto") -> Optional[Any]:
    """加载并缓存 CrossEncoder；失败只 warn 一次，本进程不再重试。"""
    dev = resolve_device(device)
    key = (model_name, dev)
    if key in _CE_MODELS:
        return _CE_MODELS[key]
    if _ce_blocked(key):
        return None
    if not allow_local_model_download() and is_model_cached_locally(model_name) is False:
        _ce_mark_failed(key, "cache-missing")
        _warn_once(
            f"ce-cache:{key}",
            f"精排模型 {model_name} 不在本机缓存，且未允许联网下载"
            "（HM_LOCAL_MODEL_ALLOW_DOWNLOAD=0），本进程回退纯加权精排",
        )
        return None
    try:
        from sentence_transformers import CrossEncoder  # 可选依赖
    except Exception as exc:
        _ce_mark_failed(key, "import-failed")
        _warn_once(f"ce-import:{key}", f"sentence-transformers 不可用（{exc}），精排回退纯加权")
        return None
    try:
        model = CrossEncoder(
            model_name,
            device=dev,
            max_length=512,
            local_files_only=not allow_local_model_download(),
        )
        _CE_MODELS[key] = model
        log.info("本地精排就绪：%s（device=%s）", model_name, dev)
        return model
    except Exception as exc:  # 模型缺失/下载失败/显存不足
        _ce_mark_failed(key, "load-failed")
        _warn_once(
            f"ce-load:{key}",
            f"精排模型 {model_name} 加载失败（device={dev}），本进程回退纯加权精排：{exc}",
        )
        return None


def _ce_predict(model: Any, pairs: List[List[str]]) -> List[float]:
    import numpy as np

    out = model.predict(pairs, show_progress_bar=False, convert_to_numpy=True)
    return [float(x) for x in np.asarray(out).reshape(-1)]


def _ce_run(model_name: str, device: str, pairs: List[List[str]]) -> Optional[List[float]]:
    """加载 + 推理放同一个任务里，这样「加载卡住」也能被超时兜住。"""
    model = load_cross_encoder(model_name, device)
    if model is None:
        return None
    return _ce_predict(model, pairs)


def _ce_load_timeout() -> float:
    """模型加载单独给预算：权重 2.3 GB，冷盘 + CUDA 初始化实测 13.6s，留足余量。"""
    return float(getattr(settings, "rerank_load_timeout_seconds", 180.0) or 180.0)


def _ce_prepare(model_name: str, device: str) -> Optional[Any]:
    """在精排线程池里加载模型，用「加载预算」而不是「推理预算」卡超时。

    旧实现把加载和推理塞进同一个 timeout：冷启动首个请求必然先撞 12s 推理预算 →
    被判定 timeout → 本进程整段回退加权，等于真模型一次都用不上。
    """
    key = (model_name, resolve_device(device))
    try:
        model = _ce_pool().submit(load_cross_encoder, model_name, device).result(timeout=_ce_load_timeout())
    except concurrent.futures.TimeoutError:
        _ce_mark_failed(key, "load-timeout")
        _warn_once(
            f"ce-load-timeout:{key}",
            f"精排模型加载超时（>{_ce_load_timeout():.0f}s），本进程回退纯加权精排",
        )
        return None
    except Exception as exc:
        _ce_mark_failed(key, "load-failed")
        _warn_once(f"ce-load-exc:{key}", f"精排模型加载异常，本进程回退纯加权精排：{exc}")
        return None
    return model


def warm_models() -> Dict[str, Any]:
    """启动预热：先把向量层与精排层加载到内存，首单不必把加载时间算进检索预算。

    返回 {embedding: 状态, rerank: 状态}，只做尽力而为——任何一步失败都不影响服务启动。
    """
    out: Dict[str, Any] = {}

    provider = (getattr(settings, "embedding_provider", "hash") or "hash").strip().lower()
    if provider in {"sentence-transformers", "local", "st"}:
        started = time.perf_counter()
        try:
            from common.llm import sentence_transformer_embed  # 与检索共用同一份模型缓存

            model_name = getattr(settings, "embedding_model_local", "") or "BAAI/bge-small-zh-v1.5"
            vecs = sentence_transformer_embed(
                ["拍照搜题闪退 学习机 版本 5.4.0"], model_name, getattr(settings, "embedding_device", "auto")
            )
            if vecs:
                out["embedding"] = {
                    "status": "ok",
                    "model": model_name,
                    "dim": len(vecs[0]),
                    "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
                }
            else:
                out["embedding"] = {"status": "failed", "error": "encoder 未返回向量（已降级哈希）"}
        except Exception as exc:
            out["embedding"] = {"status": "failed", "error": str(exc)[:200]}
    else:
        out["embedding"] = {"status": "skipped", "provider": provider}

    rprov = (getattr(settings, "rerank_provider", "weighted") or "weighted").strip().lower()
    if rprov in _CE_ALIASES:
        started = time.perf_counter()
        model = _ce_prepare(settings.rerank_model, getattr(settings, "rerank_device", "auto"))
        out["rerank"] = {
            "status": "ok" if model is not None else "failed",
            "model": settings.rerank_model,
            "device": resolve_device(getattr(settings, "rerank_device", "auto")),
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
        }
    else:
        out["rerank"] = {"status": "skipped", "provider": rprov}
    return out


def cross_encoder_scores(
    query: str,
    passages: Sequence[str],
    model_name: str = "",
    device: str = "",
    timeout: Optional[float] = None,
) -> Optional[List[float]]:
    """返回 [0,1] 的精排分；任何失败（含超时）返回 None，由调用方回退加权。"""
    if not passages:
        return []
    model_name = model_name or settings.rerank_model
    device = device or getattr(settings, "rerank_device", "auto")
    if timeout is None:
        timeout = float(getattr(settings, "rerank_timeout_seconds", 12.0))
    key = (model_name, resolve_device(device))
    if _ce_blocked(key):
        return None
    pairs = [[query, str(p)[:2000]] for p in passages]
    # 加载走独立预算（见 _ce_prepare），推理才吃 timeout —— 稳态 24 对约 100ms
    model = _ce_prepare(model_name, device)
    if model is None:
        return None
    try:
        raw = _ce_pool().submit(_ce_predict, model, pairs).result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        _ce_mark_failed(key, "timeout")
        _warn_once(
            f"ce-timeout:{model_name}",
            f"精排推理超时（>{timeout:.0f}s），本进程回退纯加权精排",
        )
        return None
    except Exception as exc:
        _ce_mark_failed(key, "infer-error")
        _warn_once(f"ce-infer:{model_name}", f"精排推理异常，本进程回退纯加权精排：{exc}")
        return None
    if raw is None:
        return None
    if len(raw) != len(pairs):
        _warn_once("ce-shape", f"精排输出条数不匹配（{len(raw)} != {len(pairs)}），回退纯加权")
        return None
    # sentence-transformers 版本差异：有的直接给概率，有的给 logit
    if all(0.0 <= v <= 1.0 for v in raw):
        return raw
    return _sigmoid(raw)


# --------------------------------------------------------------------------- #
# 检索器
# --------------------------------------------------------------------------- #
class HybridRetriever:
    def __init__(self) -> None:
        self.weights = dict(settings.rag_weights)
        self.store = get_vector_store()
        self.graph = get_graph_store()

    # ------------------------------------------------------------------ #
    def _user_docs(self, snapshot: Dict[str, Any]) -> List[Candidate]:
        """把工单里的结构化补充信息当作一路语料（权重最高：0.5）。"""
        extra = snapshot.get("extra_info") or {}
        fields = {
            "设备型号": snapshot.get("device_model") or extra.get("device_model"),
            "系统版本": extra.get("os_version"),
            "APP版本": snapshot.get("app_version") or extra.get("app_version"),
            "功能模块": snapshot.get("function_module") or extra.get("function_module"),
            "报错码": extra.get("error_code"),
            "复现步骤": extra.get("reproduce_step"),
            "影响范围": extra.get("affected_scope") or snapshot.get("affected_scope"),
        }
        parts = [f"{k}：{v}" for k, v in fields.items() if v]
        if not parts:
            return []
        text = "；".join(parts)
        title = f"{snapshot.get('ticket_no', '')} 用户补充信息".strip()
        return [
            Candidate(
                route="user_supplement",
                source_id=f"ticket:{snapshot.get('ticket_no', '')}",
                title=title,
                snippet=text,
                semantic=1.0,  # 用户自述天然最相关
                quality=1.0,
            )
        ]

    # ------------------------------------------------------------------ #
    def retrieve(
        self,
        db: Session,
        snapshot: Dict[str, Any],
        query: str = "",
        top_k: Optional[int] = None,
        rerank_n: Optional[int] = None,
    ) -> Dict[str, Any]:
        top_k = top_k or settings.rag_top_k
        rerank_n = rerank_n or settings.rag_rerank_top_n
        if not query:
            query = " ".join(
                filter(
                    None,
                    [
                        snapshot.get("title", ""),
                        snapshot.get("content", ""),
                        snapshot.get("problem_type_label") or name_of(snapshot.get("problem_type", "")),
                    ],
                )
            )
        candidates: List[Candidate] = []
        stats: Dict[str, int] = {"business_doc": 0, "user_supplement": 0, "history_case": 0}

        # 1) 业务文档
        for entry, score in self.store.search(query, top_k=top_k, doc_types={"business_doc"}, db=db):
            candidates.append(self._from_entry("business_doc", entry, score))
            stats["business_doc"] += 1
        # 2) 历史工单经验
        for entry, score in self.store.search(
            query, top_k=top_k, doc_types={"history_case"}, business_line=snapshot.get("business_line", ""), db=db
        ):
            candidates.append(self._from_entry("history_case", entry, score))
            stats["history_case"] += 1
        # 3) 用户补充信息（结构化字段 + 同型号/同版本的历史补充）
        for cand in self._user_docs(snapshot):
            candidates.append(cand)
            stats["user_supplement"] += 1

        # ---- 第一层：加权分（旧公式）+ 词面重叠 + 质量分 + 图上下文加成 ----
        bl = snapshot.get("business_line") or ""
        for cand in candidates:
            lexical = lexical_overlap(query, f"{cand.title} {cand.snippet}")
            graph_bonus = 0.05 if (bl and bl in (cand.tags or [])) else 0.0
            cand.lexical = lexical
            cand.weighted_raw = weighted_raw(
                cand.route, cand.semantic, lexical, cand.quality, graph_bonus, self.weights
            )
            cand.weighted = weighted_normalized(cand.weighted_raw, cand.route, self.weights)
            cand.scored = cand.weighted_raw  # 默认（纯加权）分数
        candidates.sort(key=lambda c: -c.scored)

        # 去重（同 source_id 只留最高分）
        seen: set = set()
        ranked: List[Candidate] = []
        for cand in candidates:
            key = (cand.route, cand.source_id)
            if key in seen:
                continue
            seen.add(key)
            ranked.append(cand)

        rerank_info: Dict[str, Any] = {
            "provider": "weighted",
            "model": settings.rerank_model,
            "latency_ms": 0.0,
        }
        pruned = 0
        provider = (settings.rerank_provider or "weighted").strip().lower()
        if provider == "api":
            _warn_once("rerank-api", "rerank_provider=api 尚未实现，按纯加权处理")
            rerank_info["fallback_reason"] = "api-not-implemented"
        elif provider in _CE_ALIASES and ranked:
            max_pairs = int(getattr(settings, "rag_rerank_max_pairs", 24) or 24)
            budget = min(len(ranked), max(max_pairs, rerank_n))
            subset = ranked[:budget]
            pruned = len(ranked) - budget
            started = time.perf_counter()
            scores = cross_encoder_scores(
                query, [f"{c.title}。{c.snippet}" for c in subset]
            )
            rerank_info["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
            if scores is not None and len(scores) == len(subset):
                ce_w = float(getattr(settings, "rag_rerank_ce_weight", 0.65))
                for cand, ce in zip(subset, scores):
                    cand.ce = float(ce)
                    cand.scored = ce_w * cand.ce + float(
                        getattr(settings, "rag_rerank_weighted_weight", 0.35)
                    ) * cand.weighted
                ranked = subset
                rerank_info["provider"] = "cross-encoder"
            else:
                rerank_info["fallback_reason"] = "model-unavailable-or-failed"
        elif provider and provider not in _WEIGHTED_ALIASES:
            _warn_once(f"rerank-unknown:{provider}", f"未知 rerank_provider={provider}，按纯加权处理")
            rerank_info["fallback_reason"] = f"unknown-provider:{provider}"

        # 精排后重新排序（纯加权路径下顺序不变，仅稳定重排）
        ranked.sort(key=lambda c: -c.scored)

        evidence = [c.as_evidence() for c in ranked[:rerank_n]]
        try:
            graph_ctx = self.graph.context_for(db, snapshot.get("business_line", ""), snapshot.get("problem_type", ""))
        except Exception as exc:  # 图不可用不阻塞推荐
            log.warning("图谱上下文获取失败：%s", exc)
            graph_ctx = {}
        return {
            "evidence": evidence,
            "graph_context": graph_ctx,
            "stats": {
                "candidates": len(candidates),
                "returned": len(evidence),
                "by_route": stats,
                "weights": self.weights,
                "rerank": rerank_info,
                "pruned": pruned,
            },
        }

    @staticmethod
    def _from_entry(route: str, entry: VectorEntry, score: float) -> Candidate:
        return Candidate(
            route=route,
            source_id=f"doc:{entry.doc_id}#{entry.chunk_id}",
            title=entry.title,
            snippet=entry.text,
            semantic=score,
            quality=entry.quality,
            tags=list(entry.tags or []) + ([entry.business_line] if entry.business_line else []),
        )


_retriever: Optional[HybridRetriever] = None


def get_retriever() -> HybridRetriever:
    global _retriever
    if _retriever is None:
        _retriever = HybridRetriever()
    return _retriever
