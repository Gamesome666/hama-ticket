"""Agent 产出契约 + AI 卡片契约（backend 与 agent_service 的接口边界）。

后端只认这里的结构，Agent 层怎么实现都行；反之 Agent 层产出的任何东西
都必须先过这里的 Pydantic 校验，否则视为失败（宁可转人工，不许误导用户）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

AGENTS = ("classify", "extract", "recommend", "talktrack", "deposit", "writeback")

AGENT_LABELS = {
    "classify": "分流分类 Agent",
    "extract": "内容提取 Agent",
    "recommend": "方案推荐 Agent",
    "talktrack": "分类话术 Agent",
    "deposit": "经验沉淀 Agent",
    "writeback": "方案回流消费者",
}

EvidenceSource = Literal["business_doc", "user_supplement", "history_case"]
Verdict = Literal["resolved", "unresolved", "unknown"]


class DiscoveredEntity(BaseModel):
    """处理工单时自动发现的新类别，登记进本体。"""

    type_code: str = "problem_category"
    code: str
    name: str
    reason: str = ""


class ClassificationResult(BaseModel):
    business_line: str = "unknown"
    problem_type: str = "unknown"
    confidence: float = 0.0
    need_human: bool = True
    is_known_issue: bool = False
    resolution_verdict: Verdict = "unknown"
    reason: str = ""
    discovered_entities: List[DiscoveredEntity] = Field(default_factory=list)

    @field_validator("confidence")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))


class ExtractedInfo(BaseModel):
    summary: str = ""
    device_model: str = ""
    app_version: str = ""
    error_code: str = ""
    occurred_scene: str = ""
    user_expectation: str = ""
    urgency: str = "normal"
    key_facts: List[str] = Field(default_factory=list)
    missing_info: List[str] = Field(default_factory=list)
    search_query: str = ""
    user_supplement: str = ""  # 用户补充信息（RAG 第二路语料）


class EvidenceItem(BaseModel):
    source_type: EvidenceSource
    source_id: str
    title: str
    snippet: str
    score: float = 0.0
    weight: float = 0.0
    weighted_score: float = 0.0
    rerank_score: float = 0.0
    ref: str = ""


class SolutionStep(BaseModel):
    step: int = 1
    action: str
    owner: str = "客服"
    eta: str = ""


class RecommendationResult(BaseModel):
    summary: str = ""
    steps: List[SolutionStep] = Field(default_factory=list)
    confidence: float = 0.0
    need_human: bool = True
    talk_track: str = ""
    evidence: List[EvidenceItem] = Field(default_factory=list)
    known_issue: bool = False
    escalate_reason: str = ""
    source_breakdown: Dict[str, int] = Field(default_factory=dict)

    @field_validator("confidence")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))


class TalkTrackResult(BaseModel):
    category_explain: str = ""
    reply_to_user: str = ""
    follow_up: List[str] = Field(default_factory=list)
    confidence: float = 0.0
    need_human: bool = True


class DepositResult(BaseModel):
    should_deposit: bool = False
    title: str = ""
    content: str = ""
    tags: List[str] = Field(default_factory=list)
    quality: float = 1.0
    reason: str = ""


class RoutingSuggestion(BaseModel):
    target_role: str = "dev"
    target_team: str = "产研支撑组"
    assignee_id: Optional[int] = None
    assignee_name: str = ""
    source: str = "role_routing"  # role_routing / duty / fallback
    note: str = ""


class AICard(BaseModel):
    """工单详情页的「AI 智能分析」卡片。"""

    status: str = "none"
    run_id: Optional[int] = None
    trace_id: str = ""
    chain: str = ""
    model: str = ""
    business_line: str = ""
    business_line_name: str = ""
    problem_type: str = ""
    problem_type_name: str = ""
    confidence: float = 0.0
    need_human: bool = True
    known_issue: bool = False
    verdict: str = ""
    summary: str = ""
    steps: List[SolutionStep] = Field(default_factory=list)
    talk_track: str = ""
    evidence: List[EvidenceItem] = Field(default_factory=list)
    escalate_reason: str = ""
    extraction: Optional[ExtractedInfo] = None
    routing: Optional[RoutingSuggestion] = None
    adopted: bool = False
    adopted_by_name: str = ""
    adopted_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    error: str = ""


class AdoptRequest(BaseModel):
    note: str = ""
    force: bool = False  # 置信度低时强制采纳


class RejectRequest(BaseModel):
    reason: str = ""


class HarnessTrace(BaseModel):
    """Harness 执行轨迹（工具调用、轮数、降级），用于可观测与排查。"""

    rounds: int = 0
    tool_calls: List[Dict[str, Any]] = Field(default_factory=list)
    skills_loaded: List[str] = Field(default_factory=list)
    degraded: bool = False
    degrade_reason: str = ""
    model: str = ""
    tokens: int = 0


class AgentOutput(BaseModel):
    """单个 Agent 的最终产出（写 agent_steps.output）。"""

    agent: str
    ok: bool = True
    data: Dict[str, Any] = Field(default_factory=dict)
    trace: HarnessTrace = Field(default_factory=HarnessTrace)
    latency_ms: int = 0
