"""全局配置。所有可调参数走环境变量（前缀 HM_）或 .env。"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Dict

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"

# .env 里的值默认只进 Settings 实例，不进 os.environ；而 runtime/tracing/ml 等模块用
# os.getenv("HM_xxx") 就地读开关（如 HM_ORCHESTRATOR、HM_LANGGRAPH_CHECKPOINT）。
# 这里统一灌一次，保证「写进 .env 就等于生效」。override=False → 显式环境变量（含
# tests/conftest.py 的强制覆盖）永远优先。
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env", override=False)
except Exception:  # pragma: no cover - 缺 python-dotenv 时退化为纯环境变量
    pass


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="HM_",
        env_file=(str(ROOT_DIR / ".env"), ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---------- 基础 ----------
    app_name: str = "hm-ticket-agent"
    env: str = "dev"
    debug: bool = True
    secret_key: str = "hm-ticket-agent-dev-secret-please-change"
    access_token_ttl_minutes: int = 720
    cors_origins: str = "*"

    # ---------- 存储（四存储） ----------
    # MySQL 业务库；本地默认 SQLite，改 HM_DATABASE_URL 即可切 MySQL
    database_url: str = f"sqlite:///{(DATA_DIR / 'hm_ticket.db').as_posix()}"
    redis_url: str = ""  # 空 → 进程内幂等/缓存实现
    kafka_bootstrap: str = ""  # 空 → 进程内事件总线（embedded 模式）
    kafka_group_prefix: str = "hm-ticket"
    neo4j_uri: str = ""
    neo4j_user: str = "neo4j"
    neo4j_password: str = "hm_ticket_2026"
    milvus_uri: str = ""
    vector_store_dir: str = str(DATA_DIR / "vectors")

    # ---------- Embedding / Rerank ----------
    embedding_provider: str = "hash"  # hash | api | sentence-transformers
    # API 侧模型名（provider=api 时用），与本地模型名分开，避免 ST 去加载 API 模型名
    embedding_model: str = "text-embedding-3-small"
    # 本地 sentence-transformers 模型（provider=sentence-transformers 时用）
    embedding_model_local: str = "BAAI/bge-small-zh-v1.5"
    embedding_device: str = "auto"  # auto → cuda 可用则 cuda，否则 cpu
    embedding_dim: int = 512  # 必须与本地模型输出维度一致（bge-small-zh = 512）
    rerank_provider: str = "local"  # local(CrossEncoder) | weighted/off(纯加权) | api(未实现→weighted)
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rerank_device: str = "auto"
    rerank_timeout_seconds: float = 12.0  # 单次精排推理硬超时，超时整条回退加权
    rerank_load_timeout_seconds: float = 180.0  # 模型加载单独预算（2.3GB 权重 + CUDA 初始化）
    rerank_warmup: bool = True  # 启动后台预热向量层/精排层，避免首单吃加载时间
    # 本地模型未缓存时是否允许在请求线程里联网下载（默认关：避免单条工单被 2GB 下载挂死）
    local_model_allow_download: bool = False
    # 最终分 = ce_weight * 精排分 + weighted_weight * 归一化加权分
    rag_rerank_ce_weight: float = 0.65
    rag_rerank_weighted_weight: float = 0.35
    rag_rerank_max_pairs: int = 24  # 送进 CrossEncoder 的候选上限（按加权分预剪枝）

    # ---------- LLM 网关 ----------
    llm_mode: str = "auto"  # auto | live | mock
    llm_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-v4.1-flash"
    llm_fallback_model: str = "deepseek-v4-pro"
    llm_session_header: str = "hm-ticket-agent"
    llm_timeout_seconds: float = 90.0
    llm_max_retries: int = 2

    # ---------- Agent ----------
    agent_embedded: bool = True  # True: 后端进程内跑 Agent（开发）；False: 独立容器 + Kafka
    agent_api_url: str = "http://127.0.0.1:8001"
    agent_max_rounds: int = 6
    agent_timeout_seconds: float = 180.0
    agent_skill_cache_ttl: float = 2.0
    agent_concurrency: int = 4

    # ---------- RAG ----------
    rag_top_k: int = 10
    rag_rerank_top_n: int = 5
    # 三路加权：业务文档 0.2 / 用户补充信息 0.5 / 历史工单经验 0.3
    rag_weight_business_doc: float = 0.2
    rag_weight_user_supplement: float = 0.5
    rag_weight_history_case: float = 0.3

    # ---------- 可观测 ----------
    langfuse_enabled: bool = False
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "http://langfuse:3000"
    metrics_token: str = ""

    # ---------- 启动行为 ----------
    seed_on_start: bool = True
    serve_frontend: bool = False
    # 冷启动时数据库可能「TCP 已通但业务库未就绪」（MySQL 首次初始化镜像）。
    # 这里按 次数 × 间隔 退避重试，避免进程直接退出 → 容器重启 → 容器 IP 重排 → 反代 502。
    db_init_retries: int = 30
    db_init_retry_delay_seconds: float = 2.0
    frontend_dist: str = str(ROOT_DIR / "frontend" / "dist")

    # ---------- 微调（ml/ 目录读取） ----------
    ft_base_model: str = "Qwen/Qwen2.5-7B-Instruct"
    ft_output_dir: str = str(ROOT_DIR / "ml" / "output")

    @property
    def rag_weights(self) -> Dict[str, float]:
        return {
            "business_doc": self.rag_weight_business_doc,
            "user_supplement": self.rag_weight_user_supplement,
            "history_case": self.rag_weight_history_case,
        }

    @property
    def sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    def ensure_dirs(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        Path(self.vector_store_dir).mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s


settings = get_settings()


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
