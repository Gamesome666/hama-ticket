"""LLM / Embedding 传输层（OpenAI 兼容网关）。

设计原则：
- 只做**传输**，不做业务判断；业务降级策略在 Agent 层（HeuristicEngine）。
- `auto` 模式下首次失败会熔断 N 秒并返回 None，调用方自行降级 —— 保证离线可跑。
- 默认对接 opencode 网关（需 x-opencode-session 头）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from common.config import Settings, settings as default_settings

log = logging.getLogger("common.llm")

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


@dataclass
class LLMResult:
    text: str = ""
    model: str = ""
    tokens: int = 0
    mode: str = "mock"  # live | mock
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    error: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里稳健地抠出第一个 JSON 对象。"""
    if not text:
        return None
    candidates: List[str] = []
    m = _FENCE_RE.search(text)
    if m:
        candidates.append(m.group(1).strip())
    candidates.append(text.strip())
    # 截取第一个平衡的 {...}
    start = text.find("{")
    if start >= 0:
        depth = 0
        for i in range(start, len(text)):
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start : i + 1])
                    break
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


class LLMClient:
    def __init__(self, cfg: Optional[Settings] = None):
        self.cfg = cfg or default_settings
        self._client: Optional[httpx.Client] = None
        self._degraded_until = 0.0
        self.calls = 0
        self.tokens = 0
        self.failures = 0

    # ------------------------------------------------------------------ #
    # 基础
    # ------------------------------------------------------------------ #
    @property
    def configured(self) -> bool:
        return bool(self.cfg.llm_api_key) and self.cfg.llm_mode != "mock"

    @property
    def available(self) -> bool:
        return self.configured and time.time() >= self._degraded_until

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                timeout=httpx.Timeout(self.cfg.llm_timeout_seconds, connect=10.0),
                headers={
                    "Authorization": f"Bearer {self.cfg.llm_api_key}",
                    "Content-Type": "application/json",
                    "x-opencode-session": self.cfg.llm_session_header,
                },
            )
        return self._client

    def _mark_degraded(self, err: str, seconds: float = 60.0) -> None:
        self.failures += 1
        self._degraded_until = time.time() + seconds
        log.warning("LLM 熔断 %.0fs：%s", seconds, err[:300])

    def _post(self, path: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        url = self.cfg.llm_base_url.rstrip("/") + path
        last_err = ""
        for attempt in range(self.cfg.llm_max_retries + 1):
            try:
                resp = self._http().post(url, json=body)
                if resp.status_code >= 400:
                    last_err = f"HTTP {resp.status_code}: {resp.text[:400]}"
                    if resp.status_code in (401, 403):
                        break
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return resp.json()
            except Exception as exc:  # 网络/超时
                last_err = f"{type(exc).__name__}: {exc}"
                time.sleep(0.6 * (attempt + 1))
        self._mark_degraded(last_err)
        return None

    # ------------------------------------------------------------------ #
    # Chat
    # ------------------------------------------------------------------ #
    def chat(
        self,
        messages: Sequence[Dict[str, Any]],
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        json_mode: bool = False,
        model: Optional[str] = None,
    ) -> LLMResult:
        if not self.available:
            return LLMResult(mode="mock", error="llm-unavailable")

        body: Dict[str, Any] = {
            "model": model or self.cfg.llm_model,
            "messages": list(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        data = self._post("/chat/completions", body)
        self.calls += 1
        if not data:
            return LLMResult(mode="mock", error="llm-failed")

        try:
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            usage = data.get("usage") or {}
            tokens = int(usage.get("total_tokens") or 0)
            self.tokens += tokens
            return LLMResult(
                text=msg.get("content") or "",
                model=data.get("model") or body["model"],
                tokens=tokens,
                mode="live",
                tool_calls=msg.get("tool_calls") or [],
                raw=data,
            )
        except Exception as exc:  # 结构异常
            self._mark_degraded(f"parse: {exc}", 30)
            return LLMResult(mode="mock", error="llm-parse")

    def chat_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.1,
        max_tokens: int = 2048,
        model: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        res = self.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=True,
            model=model,
        )
        if res.mode != "live":
            return None
        return extract_json(res.text)

    # ------------------------------------------------------------------ #
    # Embedding
    # ------------------------------------------------------------------ #
    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        if not texts:
            return []
        provider = (self.cfg.embedding_provider or "hash").strip().lower()
        if provider == "api" and self.available:
            data = self._post(
                "/embeddings", {"model": self.cfg.embedding_model, "input": list(texts)}
            )
            if data and data.get("data"):
                return [d["embedding"] for d in data["data"]]
            _warn_once("api-embed", "Embedding API 失败，降级为本地哈希向量")
        if provider in _LOCAL_ST_ALIASES:
            # 关键：本地 ST 分支必须用 embedding_model_local，不能用 API 模型名
            vecs = _sentence_transformer_embed(
                texts,
                model_name=getattr(self.cfg, "embedding_model_local", "") or DEFAULT_LOCAL_EMBEDDING,
                device=getattr(self.cfg, "embedding_device", "auto"),
            )
            if vecs:
                return vecs
            _warn_once("st-embed", "本地 embedding 不可用，本进程降级为哈希向量")
        return [hash_embedding(t, self.cfg.embedding_dim) for t in texts]

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


# --------------------------------------------------------------------------- #
# 本地确定性向量（离线可用、跨进程一致）
# --------------------------------------------------------------------------- #
_ZH_STOP = set("的了是在我你他她它和与及或就都而也不很没有这个那个一个什么怎么为什么")


def _ngrams(text: str) -> List[str]:
    text = re.sub(r"\s+", "", text.lower())
    grams: List[str] = []
    for n in (1, 2, 3):
        for i in range(len(text) - n + 1):
            g = text[i : i + n]
            if g in _ZH_STOP:
                continue
            grams.append(g)
    return grams


def hash_embedding(text: str, dim: int = 512) -> List[float]:
    vec = [0.0] * dim
    for g in _ngrams(text):
        h = hashlib.md5(g.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "big") % dim
        sign = 1.0 if h[4] % 2 == 0 else -1.0
        vec[idx] += sign * (1.0 + math.log1p(len(g)))
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


# --------------------------------------------------------------------------- #
# 本地 sentence-transformers（可选依赖，模型缺失时整条链路优雅降级）
# --------------------------------------------------------------------------- #
DEFAULT_LOCAL_EMBEDDING = "BAAI/bge-small-zh-v1.5"
_LOCAL_ST_ALIASES = {"sentence-transformers", "sentence_transformers", "st", "local"}

_WARNED: set = set()          # 进程内只提示一次的告警键
_ST_MODELS: Dict[tuple, Any] = {}          # (model, device) → SentenceTransformer 单例
_ST_FAILED: Dict[tuple, tuple] = {}        # (model, device) → (失败时间, 原因)
# 「缓存还没下完」这种失败允许冷却后自动重试，模型下完无需重启进程
CACHE_RETRY_SECONDS = 120.0


def _blocked(failed: Dict[tuple, tuple], key: tuple) -> bool:
    rec = failed.get(key)
    if not rec:
        return False
    ts, reason = rec
    if reason == "cache-missing":
        if time.time() - ts >= CACHE_RETRY_SECONDS:
            failed.pop(key, None)  # 冷却到期：允许再试（可能刚下完）
            return False
    return True


def _warn_once(key: str, msg: str) -> None:
    """同一个键只 warn 一次，避免每个请求刷屏。"""
    if key in _WARNED:
        return
    _WARNED.add(key)
    log.warning(msg)


def resolve_device(pref: str = "auto") -> str:
    """auto → 有 CUDA 用 cuda，否则 cpu；显式值原样返回。"""
    pref = (pref or "auto").strip().lower()
    if pref and pref != "auto":
        return pref
    try:
        import torch  # 可选依赖

        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"


def allow_local_model_download() -> bool:
    """是否允许在请求线程里联网拉模型权重（默认关，避免单次请求被大文件下载挂死）。"""
    return bool(getattr(default_settings, "local_model_allow_download", False))


def is_model_cached_locally(model_name: str) -> Optional[bool]:
    """权重是否可用。

    True  = 本地目录里有权重文件，或 HF 缓存命中；
    False = 明确没有（离线加载必然失败）；
    None  = 判断不了（按「可尝试」处理）。

    支持两种 model_name：HF repo id（BAAI/bge-reranker-v2-m3）或本地目录绝对路径
    （C:\\Users\\...\\models\\bge-reranker-v2-m3，curl 手工下载的场景）。
    """
    path = Path(str(model_name).strip())
    try:
        if path.exists():
            if path.is_dir():
                for filename in ("model.safetensors", "pytorch_model.bin"):
                    weight = path / filename
                    if weight.is_file() and weight.stat().st_size > 0:
                        return True
                return False  # 目录在但没权重（下载未完成）
            return path.stat().st_size > 0
    except Exception:
        return None
    try:
        from huggingface_hub import try_to_load_from_cache

        try:
            from huggingface_hub.constants import _CACHED_NO_EXIST  # type: ignore
        except Exception:
            _CACHED_NO_EXIST = "_CACHED_NO_EXIST"  # type: ignore
    except Exception:
        return None
    try:
        for filename in ("model.safetensors", "pytorch_model.bin"):
            got = try_to_load_from_cache(str(model_name), filename)
            if isinstance(got, str) and got != _CACHED_NO_EXIST:
                return True
        return False
    except Exception:
        return None


def load_sentence_transformer(model_name: str, device: str = "auto") -> Optional[Any]:
    """按 (model, device) 缓存模型单例；加载失败只 warn 一次并返回 None。"""
    dev = resolve_device(device)
    key = (model_name, dev)
    if key in _ST_MODELS:
        return _ST_MODELS[key]
    if _blocked(_ST_FAILED, key):
        return None
    if not allow_local_model_download() and is_model_cached_locally(model_name) is False:
        _ST_FAILED[key] = (time.time(), "cache-missing")
        _warn_once(
            f"st-cache:{key}",
            f"本地 embedding 模型 {model_name} 不在本机缓存/目录里没有权重，且未允许联网下载"
            "（HM_LOCAL_MODEL_ALLOW_DOWNLOAD=0），本进程降级哈希向量",
        )
        return None
    try:
        from sentence_transformers import SentenceTransformer  # 可选依赖
    except Exception as exc:
        _ST_FAILED[key] = (time.time(), "import")
        _warn_once(f"st-import:{key}", f"sentence-transformers 不可用（{exc}），向量层走哈希降级")
        return None
    try:
        model = SentenceTransformer(
            model_name, device=dev, local_files_only=not allow_local_model_download()
        )
        _ST_MODELS[key] = model
        try:
            dim = int(model.get_sentence_embedding_dimension() or 0)
        except Exception:
            dim = 0
        log.info("本地 embedding 就绪：%s（device=%s, dim=%s）", model_name, dev, dim or "?")
        return model
    except Exception as exc:  # 模型缺失/下载失败/显存不足
        _ST_FAILED[key] = (time.time(), "load")
        _warn_once(
            f"st-load:{key}",
            f"本地 embedding 模型 {model_name} 加载失败（device={dev}），本进程降级哈希向量：{exc}",
        )
        return None


def sentence_transformer_embed(
    texts: Sequence[str],
    model_name: str = DEFAULT_LOCAL_EMBEDDING,
    device: str = "auto",
) -> Optional[List[List[float]]]:
    """真实语义向量；任何异常都返回 None（调用方降级哈希）。"""
    model = load_sentence_transformer(model_name, device)
    if model is None:
        return None
    try:
        arr = model.encode(
            list(texts),
            normalize_embeddings=True,
            batch_size=32,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        return [[float(x) for x in row] for row in arr]
    except Exception as exc:
        _warn_once(f"st-encode:{model_name}", f"本地 embedding 推理失败，降级哈希向量：{exc}")
        return None


# 旧名保留（内部/第三方引用可能还在用）
_sentence_transformer_embed = sentence_transformer_embed


def local_embedding_ready(model_name: str = "", device: str = "") -> bool:
    """自检用：本地 embedding 是否能真正加载。"""
    try:
        return (
            load_sentence_transformer(
                model_name or getattr(default_settings, "embedding_model_local", DEFAULT_LOCAL_EMBEDDING),
                device or getattr(default_settings, "embedding_device", "auto"),
            )
            is not None
        )
    except Exception:
        return False


_default_client: Optional[LLMClient] = None


def get_llm() -> LLMClient:
    global _default_client
    if _default_client is None:
        _default_client = LLMClient()
    return _default_client
