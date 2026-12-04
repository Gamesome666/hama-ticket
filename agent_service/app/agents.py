"""五个 Agent：分类 / 提取 / 推荐 / 话术 / 沉淀（+ 关单判定）。

分工来自文章：
- 路由（走哪条链路、派给谁）用确定性状态机，不赌模型；
- 只有「读懂内容」的部分交给大模型：内容提取、方案推荐、分类话术。
因此每个 Agent 都是「LLM + Harness 优先，确定性启发式兜底」。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from agent_service.app.graphrag import REL_APPEARS_IN, get_graph_store
from agent_service.app.harness import AgentHarness, HarnessResult
from agent_service.app.retrieval import get_retriever
from agent_service.app.skills import get_skill_registry
from agent_service.app.tools import build_tools
from common.models import KnowledgeChunk, KnowledgeDoc, Ticket
from common.ontology import KNOWN_ISSUES, STATIC_ENTITIES, STATIC_RELATIONS, name_of, normalize_code

log = logging.getLogger("hm.agents")

# --------------------------------------------------------------------------- #
# 领域词表（分类器的先验，不依赖模型也能跑）
# --------------------------------------------------------------------------- #
PROBLEM_KEYWORDS: Dict[str, List[str]] = {
    "crash_on_launch": ["闪退", "崩溃", "打不开", "白屏", "秒退", "启动失败", "无响应", "卡死"],
    "ocr_misjudge": ["误判", "批改", "判错", "识别错", "识别不准", "打分错", "ocr", "识别成"],
    "video_stutter": ["卡顿", "掉帧", "播放卡", "缓冲", "花屏", "声音不同步", "转圈"],
    "record_lost": ["记录丢失", "不见了", "记录没", "错题没了", "丢数据", "清零", "进度没了"],
    "sync_fail": ["不同步", "没同步", "多端", "云端", "同步失败", "两个设备"],
    "login_failed": ["登录", "登陆", "验证码", "账号", "密码", "掉线", "挤下线"],
    "payment_issue": ["支付", "扣费", "退款", "订单", "付款", "会员", "续费", "重复扣"],
    "audio_issue": ["没声音", "杂音", "音量", "耳机", "听不到", "声音小"],
    "download_fail": ["下载", "离线", "缓存失败", "下载不了", "资源包"],
    "ui_display": ["显示", "错位", "遮挡", "排版", "适配", "字体", "黑边", "重叠"],
}

LINE_KEYWORDS: Dict[str, List[str]] = {
    "photo_search": ["拍照", "搜题", "识题", "拍题", "作业帮拍"],
    "video_course": ["视频", "课程", "播放", "网课", "直播", "录播"],
    "ai_tutor": ["ai", "辅导", "答疑", "讲题", "对话", "智能助手"],
    "mistake_book": ["错题", "错题本", "错题集"],
    "study_plan": ["计划", "学习计划", "打卡", "任务", "排课"],
    "parent_control": ["家长", "管控", "限制", "时长", "锁屏", "远程"],
}

URGENT_WORDS = ["投诉", "退款", "退费", "曝光", "12315", "律师", "孩子等着用", "急", "数据丢失", "丢数据"]

DEVICE_RE = re.compile(r"(hm[ _-]?pad[ _-]?(?:x1|x2|pro)|学习机\s*(?:x1|x2|pro))", re.I)
VERSION_RE = re.compile(r"\b(\d\.\d\.\d)\b")
ERROR_CODE_RE = re.compile(r"\b([A-Z]{2,6}[-_]?\d{2,6})\b")


# --------------------------------------------------------------------------- #
# 上下文与输出
# --------------------------------------------------------------------------- #
@dataclass
class AgentContext:
    db: Session
    snapshot: Dict[str, Any]
    run_id: int
    trace_id: str
    chain: str = "recommend"
    payload: Dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return snapshot_text(self.snapshot)


@dataclass
class AgentOutput:
    agent: str
    data: Dict[str, Any] = field(default_factory=dict)
    status: str = "success"
    mode: str = "heuristic"
    tokens: int = 0
    confidence: float = 0.0
    trace: Dict[str, Any] = field(default_factory=dict)
    error: str = ""


def snapshot_text(snapshot: Dict[str, Any]) -> str:
    extra = snapshot.get("extra_info") or {}
    parts = [
        snapshot.get("title", ""),
        snapshot.get("content", ""),
        " ".join(f"{k}:{v}" for k, v in extra.items() if v),
    ]
    return "\n".join(p for p in parts if p)


def _version_tuple(version: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", version or "")
    return tuple(int(n) for n in nums[:3]) if nums else ()


def _known_issue(problem_type: str, app_version: str) -> Optional[Dict[str, Any]]:
    issue = KNOWN_ISSUES.get(problem_type)
    if not issue:
        return None
    fixed = issue.get("fixed_in", "")
    cur = _version_tuple(app_version)
    fixed_t = _version_tuple(fixed)
    if cur and fixed_t and cur < fixed_t:
        return issue
    return issue if not app_version else None


# --------------------------------------------------------------------------- #
# 启发式：分类
# --------------------------------------------------------------------------- #
def score_problems(text: str) -> List[Tuple[str, int]]:
    low = (text or "").lower()
    scores: Dict[str, int] = {}
    for problem, words in PROBLEM_KEYWORDS.items():
        hits = sum(1 for w in words if w.lower() in low)
        name = (name_of(problem) or "").lower()
        if name and name in low:
            hits += 2
        if hits:
            scores[problem] = hits
    return sorted(scores.items(), key=lambda kv: -kv[1])


def business_lines_for(problem_type: str) -> List[str]:
    lines = [
        (to_code, weight)
        for rel, from_code, to_code, weight in STATIC_RELATIONS
        if rel == REL_APPEARS_IN and from_code == problem_type
    ]
    lines.sort(key=lambda x: -x[1])
    return [code for code, _ in lines]


def classify_heuristic(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    text = snapshot_text(snapshot)
    scored = score_problems(text)
    if not scored:
        return {
            "business_line": "",
            "problem_type": "",
            "confidence": 0.3,
            "keywords": [],
            "reasoning": "文本中没有命中任何已知问题类别的关键词，交给人工判断。",
            "needs_human": True,
            "human_reason": "无法归类",
        }
    problem, hits = scored[0]
    runner_up = scored[1][1] if len(scored) > 1 else 0
    confidence = 0.55 + min(0.2, 0.05 * hits)
    if hits - runner_up >= 2:
        confidence += 0.1
    lines = business_lines_for(problem)
    business_line = lines[0] if lines else ""
    if not business_line:
        low = text.lower()
        for code, words in LINE_KEYWORDS.items():
            if any(w in low for w in words):
                business_line = code
                break
    version_match = VERSION_RE.search(text)
    app_version = version_match.group(1) if version_match else str(snapshot.get("app_version") or "")
    issue = _known_issue(problem, app_version)
    if issue:
        confidence += 0.08
    confidence = round(min(confidence, 0.96), 2)
    urgent = [w for w in URGENT_WORDS if w in text]
    needs_human = confidence < 0.55 or bool(urgent)
    return {
        "business_line": business_line,
        "problem_type": problem,
        "confidence": confidence,
        "keywords": [w for w in PROBLEM_KEYWORDS[problem] if w.lower() in text.lower()][:6],
        "reasoning": f"命中「{name_of(problem) or problem}」关键词 {hits} 个，次优类别命中 {runner_up} 个。",
        "needs_human": needs_human,
        "human_reason": ("含高优舆情词：" + "、".join(urgent)) if urgent else ("置信度不足" if needs_human else ""),
        "known_issue": issue or {},
    }


# --------------------------------------------------------------------------- #
# 启发式：提取
# --------------------------------------------------------------------------- #
def extract_heuristic(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    text = snapshot_text(snapshot)
    extra = snapshot.get("extra_info") or {}
    device = DEVICE_RE.search(text)
    version = VERSION_RE.search(text)
    error_code = ERROR_CODE_RE.search(text)
    device_model = (device.group(1).lower().replace(" ", "_").replace("-", "_") if device else "") or str(
        snapshot.get("device_model") or extra.get("device_model") or ""
    )
    app_version = (version.group(1) if version else "") or str(snapshot.get("app_version") or extra.get("app_version") or "")
    problem_type = snapshot.get("problem_type") or classify_heuristic(snapshot)["problem_type"]
    modules = [
        name_of(to_code)
        for rel, from_code, to_code, _ in STATIC_RELATIONS
        if rel == "INVOLVES_MODULE" and from_code == problem_type
    ]
    scope = ""
    for word in ["所有", "全部", "全班", "多个学生", "部分", "个别", "只有我"]:
        if word in text:
            scope = word
            break
    urgency = "high" if any(w in text for w in URGENT_WORDS) else ("medium" if "急" in text else "normal")
    steps = []
    for marker in ["步骤", "复现", "操作", "点开", "点击", "打开"]:
        idx = text.find(marker)
        if idx >= 0:
            steps.append(text[idx : idx + 120].replace("\n", " "))
            break
    return {
        "device_model": device_model,
        "app_version": app_version,
        "function_module": modules[0] if modules else "",
        "error_code": error_code.group(1) if error_code else "",
        "reproduce_step": steps[0] if steps else "",
        "affected_scope": scope,
        "symptom": (snapshot.get("title") or "")[:80],
        "urgency": urgency,
        "missing_fields": [
            label
            for label, value in [("设备型号", device_model), ("APP版本", app_version), ("复现步骤", steps)]
            if not value
        ],
        "confidence": 0.6 if device_model or app_version else 0.45,
    }


# --------------------------------------------------------------------------- #
# 启发式：方案推荐
# --------------------------------------------------------------------------- #
def recommend_heuristic(
    snapshot: Dict[str, Any],
    classification: Dict[str, Any],
    extraction: Dict[str, Any],
    retrieval: Dict[str, Any],
) -> Dict[str, Any]:
    problem = classification.get("problem_type") or snapshot.get("problem_type") or ""
    version = extraction.get("app_version") or snapshot.get("app_version") or ""
    issue = _known_issue(problem, version)
    evidence = retrieval.get("evidence") or []
    graph_ctx = retrieval.get("graph_context") or {}
    steps: List[Dict[str, str]] = []
    if issue and issue.get("pattern") == "upgrade_guide":
        steps = [
            {"step": "1", "action": f"告知用户该问题在 {issue['fixed_in']} 已修复，指引升级到最新版本", "owner": "客服"},
            {"step": "2", "action": "让用户在「设置 - 检查更新」完成升级后重启学习机", "owner": "用户"},
            {"step": "3", "action": "升级后仍复现则附设备型号+日志转内容运营复测", "owner": "客服"},
        ]
        summary = f"{name_of(problem)} 是 {version or '旧版本'} 的已知问题，{issue['fixed_in']} 已修复，建议升级后关单。"
        pattern = "upgrade_guide"
    elif issue and issue.get("pattern") == "clear_cache":
        steps = [
            {"step": "1", "action": "指引清理应用缓存（设置 - 存储 - 清理缓存）后重试播放", "owner": "用户"},
            {"step": "2", "action": "仍卡顿时收集设备型号与视频 ID 转内容运营复现", "owner": "客服"},
        ]
        summary = f"{name_of(problem)} 优先走清缓存临时方案，{issue['fixed_in']} 已修复，可同步引导升级。"
        pattern = "clear_cache"
    else:
        steps = [
            {"step": "1", "action": f"按 {graph_ctx.get('problem_type') or name_of(problem) or problem} 排查 {', '.join(graph_ctx.get('modules') or []) or '对应功能模块'}", "owner": "内容运营"},
            {"step": "2", "action": "补充设备型号、APP 版本、复现步骤后复测", "owner": "客服"},
            {"step": "3", "action": "若为版本缺陷则登记到版本回归清单，评估热修", "owner": "研发"},
        ]
        summary = f"未命中已知问题，按 {name_of(problem) or problem} 常规路径排查（证据 {len(evidence)} 条）。"
        pattern = "generic_triage"
    confidence = round(min(0.95, (classification.get("confidence") or 0.5) * 0.9 + (0.05 if evidence else 0)), 2)
    needs_human = bool(classification.get("needs_human")) or confidence < 0.5 or not evidence
    return {
        "summary": summary,
        "steps": steps,
        "pattern": pattern,
        "confidence": confidence,
        "needs_human": needs_human,
        "human_reason": classification.get("human_reason") or ("" if evidence else "缺少知识库证据"),
        "evidence": evidence,
        "graph_context": graph_ctx,
    }


# --------------------------------------------------------------------------- #
# 启发式：话术
# --------------------------------------------------------------------------- #
def talktrack_heuristic(snapshot: Dict[str, Any], recommendation: Dict[str, Any], extraction: Dict[str, Any]) -> Dict[str, Any]:
    summary = recommendation.get("summary") or ""
    problem = name_of(snapshot.get("problem_type") or "") or "您反馈的问题"
    if recommendation.get("pattern") == "upgrade_guide":
        track = (
            f"您好，关于「{snapshot.get('title', problem)}」：这是旧版本（{extraction.get('app_version') or '5.3.0 及以下'}）"
            "的已知问题，最新版本已修复。请在「设置 - 检查更新」升级到最新版本后重启学习机再试；"
            "升级后若仍异常，回复我设备型号和复现步骤，我继续跟进处理。"
        )
        tone = "安抚 + 明确动作"
    elif recommendation.get("pattern") == "clear_cache":
        track = (
            "您好，播放卡顿多与本地缓存有关。请先到「设置 - 存储 - 清理缓存」后重新进入课程；"
            "如果仍然卡顿，麻烦告知设备型号和课程名称，我们安排复现排查。"
        )
        tone = "安抚 + 明确动作"
    elif recommendation.get("needs_human"):
        track = (
            f"您好，已收到您的反馈。为了准确定位「{snapshot.get('title', problem)}」的问题，"
            "麻烦补充设备型号、APP 版本（设置 - 关于）和具体操作步骤；信息齐全后我们马上安排排查并同步进展。"
        )
        tone = "稳妥 + 收集信息"
    else:
        track = f"您好，关于「{snapshot.get('title', problem)}」，我们已定位处理方式：{summary} 如仍有疑问随时回复我。"
        tone = "专业 + 结论先行"
    return {
        "talk_track": track,
        "tone": tone,
        "key_points": [p for p in [summary, extraction.get("missing_fields") and "需补充：" + "、".join(extraction["missing_fields"])] if p],
    }


# --------------------------------------------------------------------------- #
# Agent 基类
# --------------------------------------------------------------------------- #
class BaseAgent:
    name = "base"
    stage = "recommend"

    def _system(self, extra: str = "") -> str:
        registry = get_skill_registry()
        skill_block = registry.prompt_block(self.stage)
        return (
            f"你是黑马学习机（hm-pad）智能工单系统的「{self.name}」Agent。"
            "只输出一个 JSON 对象，不要解释、不要 markdown。"
            "证据不足时必须把 needs_human 置为 true，宁可转人工，不可误导用户。\n"
            f"{_ontology_catalog()}\n{skill_block}\n{extra}"
        )

    def _task(self, ctx: AgentContext, payload: Dict[str, Any]) -> str:
        return json.dumps(
            {
                "ticket": {
                    "ticket_no": ctx.snapshot.get("ticket_no"),
                    "title": ctx.snapshot.get("title"),
                    "content": (ctx.snapshot.get("content") or "")[:2000],
                    "status": ctx.snapshot.get("status"),
                    "business_line": ctx.snapshot.get("business_line"),
                    "problem_type": ctx.snapshot.get("problem_type"),
                    "app_version": ctx.snapshot.get("app_version"),
                    "device_model": ctx.snapshot.get("device_model"),
                    "extra_info": ctx.snapshot.get("extra_info") or {},
                },
                "previous": payload,
            },
            ensure_ascii=False,
        )

    async def _run_harness(self, ctx: AgentContext, payload: Dict[str, Any], fallback, extra_system: str = "") -> HarnessResult:
        harness = AgentHarness(self.name, self._system(extra_system), build_tools(ctx.db, ctx.snapshot, self.stage))
        # 把 trace 元数据带到 harness 的 agent/round/tool span 上（Langfuse 关闭时是纯 no-op）
        meta = {
            "trace_id": ctx.trace_id,
            "chain": ctx.chain,
            "run_id": ctx.run_id,
            "ticket_no": ctx.snapshot.get("ticket_no"),
            "stage": self.name,
        }
        return await harness.run(self._task(ctx, payload), fallback=fallback, meta=meta)


def _ontology_catalog() -> str:
    lines = ["业务本体可选值（只能从中选，禁止自创 code）："]
    for type_code, items in STATIC_ENTITIES.items():
        if type_code in ("business_line", "problem_category", "function_module"):
            lines.append(f"- {type_code}: " + "、".join(f"{code}={name}" for code, name, _ in items))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
class ClassifyAgent(BaseAgent):
    name = "classify"
    stage = "routing"

    async def run(self, ctx: AgentContext) -> AgentOutput:
        ctx.payload["heuristic_classification"] = classify_heuristic(ctx.snapshot)
        res = await self._run_harness(
            ctx,
            {},
            fallback=lambda: ctx.payload["heuristic_classification"],
            extra_system="任务：判断业务线(business_line)与问题类别(problem_type)，给出 confidence(0~1)、keywords、reasoning、needs_human。",
        )
        data = _normalize_classification(res.data, ctx.payload["heuristic_classification"])
        return AgentOutput(
            agent=self.name,
            data=data,
            mode=res.mode,
            tokens=res.tokens,
            confidence=float(data.get("confidence") or 0),
            trace=res.trace(),
        )


class ExtractAgent(BaseAgent):
    name = "extract"
    stage = "extract"

    async def run(self, ctx: AgentContext) -> AgentOutput:
        heuristic = extract_heuristic(ctx.snapshot)
        res = await self._run_harness(
            ctx,
            {"classification": ctx.payload.get("classification", {})},
            fallback=lambda: heuristic,
            extra_system=(
                "任务：抽取结构化信息，返回 device_model / app_version / function_module / error_code / "
                "reproduce_step / affected_scope / symptom / urgency / missing_fields / confidence。"
            ),
        )
        data = _pick(res.data, heuristic)
        return AgentOutput(
            agent=self.name,
            data=data,
            mode=res.mode,
            tokens=res.tokens,
            confidence=float(data.get("confidence") or 0.4),
            trace=res.trace(),
        )


class RecommendAgent(BaseAgent):
    name = "recommend"
    stage = "recommend"

    async def run(self, ctx: AgentContext) -> AgentOutput:
        classification = ctx.payload.get("classification") or {}
        extraction = ctx.payload.get("extraction") or {}
        retrieval = get_retriever().retrieve(
            ctx.db,
            {**ctx.snapshot, **classification},
            query=f"{ctx.snapshot.get('title','')} {classification.get('problem_type_label','')} {extraction.get('symptom','')}",
        )
        ctx.payload["retrieval"] = retrieval
        heuristic = recommend_heuristic(ctx.snapshot, classification, extraction, retrieval)
        res = await self._run_harness(
            ctx,
            {
                "classification": classification,
                "extraction": extraction,
                "evidence": retrieval.get("evidence", []),
                "graph_context": retrieval.get("graph_context", {}),
            },
            fallback=lambda: heuristic,
            extra_system=(
                "任务：基于 evidence（业务文档/用户补充/历史经验）给出可执行方案，返回 "
                "summary / steps[{step,action,owner}] / confidence / needs_human / human_reason。"
                "方案里的每一步都必须能在 evidence 或 graph_context 里找到依据。"
            ),
        )
        data = _pick(res.data, heuristic)
        data.setdefault("evidence", retrieval.get("evidence", []))
        data.setdefault("graph_context", retrieval.get("graph_context", {}))
        data["steps"] = _normalize_steps(data.get("steps")) or heuristic["steps"]
        return AgentOutput(
            agent=self.name,
            data=data,
            mode=res.mode,
            tokens=res.tokens,
            confidence=float(data.get("confidence") or 0.5),
            trace=res.trace(),
        )


class TalkTrackAgent(BaseAgent):
    name = "talktrack"
    stage = "talktrack"

    async def run(self, ctx: AgentContext) -> AgentOutput:
        recommendation = ctx.payload.get("recommendation") or {}
        extraction = ctx.payload.get("extraction") or {}
        heuristic = talktrack_heuristic(ctx.snapshot, recommendation, extraction)
        res = await self._run_harness(
            ctx,
            {"recommendation": recommendation, "extraction": extraction},
            fallback=lambda: heuristic,
            extra_system="任务：生成客服可直接复制的话术，返回 talk_track / tone / key_points。语气专业、不承诺无法兑现的时限。",
        )
        data = _pick(res.data, heuristic)
        # 模型常把话术再包一层（{talk_track:{segments:..}}），这里统一压成字符串，
        # 保证下游（TEXT 列 / 前端复制按钮）拿到的永远是文本。
        if isinstance(data, dict):
            raw = data.get("talk_track", data)
            if isinstance(raw, dict):
                data = dict(data)
                data["talk_track"] = raw.get("talk_track") or "\n\n".join(
                    str(seg.get("text") or "").strip()
                    for seg in (raw.get("segments") or [])
                    if isinstance(seg, dict) and str(seg.get("text") or "").strip()
                )
        return AgentOutput(agent=self.name, data=data, mode=res.mode, tokens=res.tokens, confidence=0.8, trace=res.trace())


class DepositAgent(BaseAgent):
    """经验沉淀：把已确认解决的工单写成历史案例，供下一单 RAG 复用。"""

    name = "deposit"
    stage = "closure"

    async def run(self, ctx: AgentContext) -> AgentOutput:
        ticket_no = ctx.snapshot.get("ticket_no") or ""
        resolution = ctx.snapshot.get("resolution") or ctx.snapshot.get("resolution_note") or ""
        recommendation = ctx.payload.get("recommendation") or {}
        classification = ctx.payload.get("classification") or {}
        steps = recommendation.get("steps") or []
        body_lines = [
            f"# {ctx.snapshot.get('title') or ticket_no}",
            f"- 工单：{ticket_no}",
            f"- 业务线：{classification.get('business_line_label') or name_of(classification.get('business_line',''))}",
            f"- 问题类别：{classification.get('problem_type_label') or name_of(classification.get('problem_type',''))}",
            f"- 设备/版本：{ctx.snapshot.get('device_model') or '-'} / {ctx.snapshot.get('app_version') or '-'}",
            f"- 用户现象：{(ctx.snapshot.get('content') or '')[:400]}",
            f"- 处理结论：{resolution or recommendation.get('summary') or '（无）'}",
        ]
        if steps:
            body_lines.append("- 处理步骤：")
            body_lines.extend(f"  {s.get('step', i + 1)}. {s.get('action', '')}（{s.get('owner', '')}）" for i, s in enumerate(steps))
        body = "\n".join(body_lines)

        existing = ctx.db.execute(
            select(KnowledgeDoc).where(KnowledgeDoc.source_ticket_no == ticket_no, KnowledgeDoc.doc_type == "history_case")
        ).scalar_one_or_none()
        if existing is not None:
            return AgentOutput(
                agent=self.name,
                data={"deposited": False, "doc_id": existing.id, "reason": "已沉淀过"},
                mode="deterministic",
                confidence=1.0,
            )

        doc = KnowledgeDoc(
            title=f"[历史经验] {ctx.snapshot.get('title') or ticket_no}",
            doc_type="history_case",
            business_line=classification.get("business_line") or ctx.snapshot.get("business_line") or "",
            problem_type=classification.get("problem_type") or ctx.snapshot.get("problem_type") or "",
            content=body,
            device_model=ctx.snapshot.get("device_model") or "",
            app_version=ctx.snapshot.get("app_version") or "",
            source_ticket_no=ticket_no,
            tags=["auto_deposit", classification.get("problem_type", "")],
            quality=1.0 if ctx.payload.get("adopted") else 0.7,
        )
        ctx.db.add(doc)
        ctx.db.flush()
        chunks = _split_chunks(body, 500, 50)
        for i, text in enumerate(chunks):
            ctx.db.add(KnowledgeChunk(doc_id=doc.id, chunk_index=i, text=text, token_len=len(text), meta={"source": "deposit"}))
        get_retriever().store.ensure(ctx.db, force=True)
        return AgentOutput(
            agent=self.name,
            data={
                "deposited": True,
                "doc_id": doc.id,
                "chunks": len(chunks),
                "summary": f"已沉淀为历史经验（{len(chunks)} 个切片）",
            },
            mode="deterministic",
            confidence=1.0,
        )


# --------------------------------------------------------------------------- #
def judge_closure(db: Session, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """关单后的第一道判断：到底有没有真正解决。"""
    text = " ".join(
        filter(None, [snapshot.get("resolution") or "", snapshot.get("resolution_note") or "", snapshot.get("content") or ""])
    )
    negative = ["未解决", "没解决", "待排查", "无解", "换机", "退货", "无法复现", "暂不处理"]
    positive = ["已升级", "升级后", "清理缓存", "已解决", "用户确认", "重启恢复", "重装"]
    neg_hits = [w for w in negative if w in text]
    pos_hits = [w for w in positive if w in text]
    if len(pos_hits) > len(neg_hits):
        return {"resolved": True, "confidence": 0.75, "reason": f"结案描述含解决动作：{'、'.join(pos_hits)}", "next": "deposit"}
    if neg_hits:
        return {"resolved": False, "confidence": 0.7, "reason": f"结案描述含未解决信号：{'、'.join(neg_hits)}", "next": "talktrack"}
    return {"resolved": None, "confidence": 0.45, "reason": "结案描述不足以判定是否真正解决", "next": "talktrack"}


def _normalize_classification(data: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(fallback)
    bl = data.get("business_line") or ""
    pt = data.get("problem_type") or ""
    valid_lines = {code for code, _, _ in STATIC_ENTITIES["business_line"]}
    valid_problems = {code for code, _, _ in STATIC_ENTITIES["problem_category"]}
    if normal := normalize_code(bl):
        for code in valid_lines:
            if normal == code or normal == normalize_code(name_of(code)):
                out["business_line"] = code
                break
    if normal := normalize_code(pt):
        for code in valid_problems:
            if normal == code or normal == normalize_code(name_of(code)):
                out["problem_type"] = code
                break
    if data.get("confidence") is not None:
        try:
            out["confidence"] = max(0.0, min(1.0, float(data["confidence"])))
        except (TypeError, ValueError):
            pass
    for key in ("keywords", "reasoning", "human_reason"):
        if data.get(key):
            out[key] = data[key]
    if data.get("needs_human") is not None:
        out["needs_human"] = bool(data["needs_human"])
    out["business_line_label"] = name_of(out.get("business_line", "")) or out.get("business_line", "")
    out["problem_type_label"] = name_of(out.get("problem_type", "")) or out.get("problem_type", "")
    return out


def _pick(data: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, Any]:
    """模型输出与启发式结果合并：模型给了的用模型，缺的用启发式补齐。"""
    merged = dict(fallback)
    for key, value in (data or {}).items():
        if value not in (None, "", [], {}):
            merged[key] = value
    return merged


def _normalize_steps(steps: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not isinstance(steps, list):
        return out
    for i, step in enumerate(steps, start=1):
        if isinstance(step, str):
            out.append({"step": str(i), "action": step, "owner": ""})
        elif isinstance(step, dict):
            out.append(
                {
                    "step": str(step.get("step") or i),
                    "action": str(step.get("action") or step.get("description") or ""),
                    "owner": str(step.get("owner") or ""),
                }
            )
    return [s for s in out if s["action"]]


def _split_chunks(text: str, size: int = 500, overlap: int = 50) -> List[str]:
    text = (text or "").strip()
    if not text:
        return []
    chunks, start = [], 0
    while start < len(text):
        chunks.append(text[start : start + size])
        start += max(size - overlap, 1)
    return chunks


AGENT_CLASSES = {
    "classify": ClassifyAgent,
    "extract": ExtractAgent,
    "recommend": RecommendAgent,
    "talktrack": TalkTrackAgent,
    "deposit": DepositAgent,
}


def get_agent(name: str) -> BaseAgent:
    cls = AGENT_CLASSES.get(name)
    if cls is None:
        raise KeyError(f"unknown agent: {name}")
    return cls()
