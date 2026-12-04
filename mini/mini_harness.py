"""最小 Harness + Agent + RAG 三合一实现（零依赖，只用标准库）

跑：python mini/mini_harness.py

三个词是嵌套关系，不是并列：

    一次任务
      └─ Harness   循环、轮数上限、单轮超时、工具分发、降级
           └─ Agent   system 提示 + task 拼装 + 挑哪几个工具 + 兜底实现
                └─ RAG   一个工具：把文本变成向量、算相似度、排序

对应本项目：
    RAG     → agent_service/app/retrieval.py + vector_store.py
    Harness → agent_service/app/harness.py
    Agent   → agent_service/app/agents.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# ══════════════════════════════════════════════════════════════
# 第 1 段  RAG
# 一个检索系统只有三件事：怎么把文本变成向量、怎么算相似度、怎么排序。
# ══════════════════════════════════════════════════════════════

TOKEN_RE = re.compile(r"[a-zA-Z]+|\d+|[\u4e00-\u9fa5]")
DIM = 256


def tokenize(text: str) -> list[str]:
    """中文按单字切，英文按词切，数字按串切。够用，不需要分词器。"""
    return TOKEN_RE.findall(text.lower())


def hash_embedding(text: str, dim: int = DIM) -> list[float]:
    """确定性向量：同一个词永远得到同一个向量，不需要模型、不需要 GPU。

    做法是「特征散列」（hashing trick）：每个词 md5 一次拿到哈希，
    前 4 字节当维度下标，第 5 字节的最低位当正负号，最后 L2 归一。
    项目里同名函数在 common/llm.py:249-257，是零依赖降级档。
    """
    vec = [0.0] * dim
    for tok in tokenize(text):
        h = hashlib.md5(tok.encode("utf-8")).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        vec[idx] += 1.0 if h[4] & 1 else -1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: list[float], b: list[float]) -> float:
    """两个已归一化的向量，点积就是余弦相似度。不用再除以模长。"""
    return sum(x * y for x, y in zip(a, b))


@dataclass
class Doc:
    doc_id: str
    text: str
    doc_type: str = "business_doc"
    quality: float = 0.8
    meta: dict = field(default_factory=dict)


class VectorIndex:
    """最小向量库：两个等长列表，线性扫描算相似度。

    项目用 Milvus，但只存 id+vector，文本和元数据一律回查关系库
    （vector_store.py:168-177）——这样改工单不必同步改向量库。
    """

    def __init__(self) -> None:
        self.docs: list[Doc] = []
        self.vecs: list[list[float]] = []

    def add(self, doc: Doc) -> None:
        self.docs.append(doc)
        self.vecs.append(hash_embedding(doc.text))

    def search(self, query: str, top_k: int = 5) -> list[tuple[float, Doc]]:
        qv = hash_embedding(query)
        scored = [(cosine(qv, v), d) for v, d in zip(self.vecs, self.docs)]
        scored.sort(key=lambda p: p[0], reverse=True)
        return scored[:top_k]


def lexical_score(query: str, text: str) -> float:
    """关键词覆盖率。检索不准的典型原因是只走向量：错误码、版本号这类
    精确串在语义空间里几乎没有区分度，必须靠字面命中补。"""
    q = set(tokenize(query))
    if not q:
        return 0.0
    return len(q & set(tokenize(text))) / len(q)


# 路线权重：业务文档给方向但不能盖过现场事实；用户自述最可信。
# 数值来自 common/config.py:94-99，不是拍脑袋——0.5 那一档代入公式正好
# 得到 0.41，与 logs/ab_ce.log 的实测值吻合。
ROUTE_WEIGHT = {"business_doc": 0.2, "user_supplement": 0.5, "history_case": 0.3}


def hybrid_search(index: VectorIndex, query: str, top_k: int = 3) -> list[tuple[float, Doc]]:
    """三路混合：语义 0.7 + 关键词 0.2 + 质量 0.06，再按路线权重缩放。

    对应 retrieval.py:100-110 的
        raw = w*semantic*0.7 + lexical*0.2 + quality*0.06 + graph_bonus
    这里省掉 graph_bonus（图片段来自本体图谱加分），其余一致。
    """
    out = []
    for sem, doc in index.search(query, top_k=top_k * 2):
        w = ROUTE_WEIGHT.get(doc.doc_type, 0.2)
        raw = w * sem * 0.7 + lexical_score(query, doc.text) * 0.2 + doc.quality * 0.06
        out.append((round(raw, 4), doc))
    out.sort(key=lambda p: p[0], reverse=True)
    return out[:top_k]


# ══════════════════════════════════════════════════════════════
# 第 2 段  Harness
# 它不决定「做什么」，只决定「怎么不失控」。
# ══════════════════════════════════════════════════════════════

@dataclass
class ToolCall:
    name: str
    args: dict


@dataclass
class LLMResp:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


@dataclass
class Tool:
    name: str
    description: str          # 模型靠这句话判断该不该调
    schema: dict              # JSON Schema，模型靠它知道参数名
    func: Callable[..., Any]


@dataclass
class AgentOutput:
    data: dict
    mode: str                 # live / heuristic
    rounds: int
    tool_calls: int


def _safe_json(text: str) -> dict:
    """模型输出常带 ```json 围栏或前后废话。用括号计数找第一个完整对象，
    正则做不到（函数体里也有花括号）。项目里是 common/llm.py:40-69。"""
    if not text:
        return {}
    start = text.find("{")
    if start < 0:
        return {"raw": text}
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return {"raw": text}
    return {"raw": text}


class Harness:
    """四个护栏：轮数上限、单轮超时、工具异常、轮数耗尽降级。

    对应 harness.py:120-309。注意它的职责边界——它不知道业务，
    只负责「模型要调工具就调，调完把结果塞回去；任何一步出问题都
    能退化成一次保底输出」。
    """

    def __init__(self, llm, tools: list[Tool], max_rounds: int = 4, timeout: float = 20.0):
        self.llm = llm
        self.tools = {t.name: t for t in tools}
        self.max_rounds = max_rounds
        self.timeout = timeout

    async def run(self, system: str, task: str, fallback: Callable[[], dict]) -> AgentOutput:
        messages: list[dict] = [
            {"role": "system", "content": system},
            {"role": "user", "content": task},
        ]
        schemas = [
            {"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.schema}}
            for t in self.tools.values()
        ]
        calls_made = 0

        for round_no in range(1, self.max_rounds + 1):
            # 护栏 1：单轮超时。模型卡住不等于任务失败，可以降级。
            try:
                resp = await asyncio.wait_for(
                    self.llm.chat(messages, tools=schemas), timeout=self.timeout
                )
            except asyncio.TimeoutError:
                print(f"  [harness] 第 {round_no} 轮超时（>{self.timeout}s）→ 降级")
                return AgentOutput(fallback(), "heuristic", round_no, calls_made)

            # 没有 tool_calls 就说明模型给答案了，循环结束
            if not resp.tool_calls:
                return AgentOutput(_safe_json(resp.content), "live", round_no, calls_made)

            # 有 tool_calls：一条 assistant 消息带全部调用，然后逐条回结果。
            # 分开发多条 assistant 消息会被部分网关拒绝。
            messages.append({
                "role": "assistant",
                "content": resp.content or "",
                "tool_calls": [
                    {"id": f"call_{round_no}_{i}", "type": "function",
                     "function": {"name": c.name,
                                  "arguments": json.dumps(c.args, ensure_ascii=False)}}
                    for i, c in enumerate(resp.tool_calls)
                ],
            })
            for i, c in enumerate(resp.tool_calls):
                calls_made += 1
                result = await self._call_tool(c)
                preview = json.dumps(result, ensure_ascii=False)
                print(f"  [harness] 第 {round_no} 轮 → {c.name}() 返回 {len(preview)} 字节")
                messages.append({
                    "role": "tool",
                    "tool_call_id": f"call_{round_no}_{i}",
                    "content": preview,
                })

        # 护栏 4：轮数耗尽。模型一直在调工具不给答案，必须有终点。
        print(f"  [harness] 轮数耗尽（{self.max_rounds}）→ 降级")
        return AgentOutput(fallback(), "heuristic", self.max_rounds, calls_made)

    async def _call_tool(self, call: ToolCall) -> Any:
        """护栏 2 和 3：工具不存在、工具抛异常，都不让整个循环崩掉，
        而是变成 {"error": ...} 回灌给模型，让它下一轮自己纠正。
        项目里同样的处理在 harness.py:91-96。"""
        tool = self.tools.get(call.name)
        if tool is None:
            return {"error": f"unknown tool: {call.name}"}
        try:
            out = tool.func(**call.args)
            return await out if asyncio.iscoroutine(out) else out
        except Exception as exc:  # noqa: BLE001
            return {"error": f"{type(exc).__name__}: {exc}"}


# ══════════════════════════════════════════════════════════════
# 第 3 段  Agent
# 四要素：system 提示 + task 拼装 + 工具子集 + 兜底实现。少一个都不算 Agent。
# ══════════════════════════════════════════════════════════════

class TicketAgent:
    """对应 agents.py:329-372 的 BaseAgent。

    和「直接调一次 LLM」的区别就在这四件事：提示是分层的、任务是从结构化
    上下文拼出来的、工具是挑过的、挂了有兜底。
    """

    stage = "classify"

    def __init__(self, harness: Harness):
        self.harness = harness

    def system(self) -> str:
        return (
            "你是学习机售后工单的分类器。\n"
            "规则：\n"
            "1. 只能依据检索到的证据下结论，不许凭常识猜。\n"
            "2. 证据不足时 need_human 必须设为 true，confidence 不超过 0.45。\n"
            "3. 宁可转人工，不可误导用户。\n"
            '必须输出 JSON：{"problem_type": str, "business_line": str, '
            '"confidence": float, "need_human": bool, "reason": str}'
        )

    def task(self, ticket: dict) -> str:
        """把结构化上下文压成一段文本。注意这里没有塞全部字段——
        塞进去的每个字都会变成 token 计费。"""
        return (
            f"工单号：{ticket['no']}\n"
            f"标题：{ticket['title']}\n"
            f"内容：{ticket['content']}\n"
            f"机型：{ticket['model']} / 版本：{ticket['version']}\n"
            "请先检索知识库，再给分类。"
        )

    def heuristic(self) -> dict:
        """兜底。项目要求每个 Agent 都必须有（agents.py:144-323），
        否则 LLM 一挂整条链失败、卡片永远空白。"""
        return {
            "problem_type": "unknown",
            "business_line": "",
            "confidence": 0.0,
            "need_human": True,
            "reason": "模型不可用，保底转人工",
        }

    async def run(self, ticket: dict) -> AgentOutput:
        return await self.harness.run(
            system=self.system(), task=self.task(ticket), fallback=self.heuristic
        )


# ══════════════════════════════════════════════════════════════
# 第 4 段  工具 + 假模型 + 主流程
# ══════════════════════════════════════════════════════════════

def build_tools(index: VectorIndex) -> list[Tool]:
    """工具就是给模型装的手。项目里 6 个（tools.py:89-145），这里 2 个够演示。"""

    def search_knowledge(query: str, top_k: int = 3) -> list[dict]:
        return [
            {"doc_id": d.doc_id, "score": s, "doc_type": d.doc_type,
             "text": d.text[:60], **d.meta}
            for s, d in hybrid_search(index, query, top_k=top_k)
        ]

    def request_human(reason: str) -> dict:
        return {"handoff": True, "reason": reason}

    return [
        Tool(
            name="search_knowledge",
            description="检索知识库，返回按混合分数排序的知识片段。",
            schema={"type": "object",
                    "properties": {"query": {"type": "string", "description": "检索词，中文"},
                                   "top_k": {"type": "integer", "default": 3}},
                    "required": ["query"]},
            func=search_knowledge,
        ),
        Tool(
            name="request_human",
            description="证据不足时主动转人工。",
            schema={"type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": ["reason"]},
            func=request_human,
        ),
    ]


class MockLLM:
    """用规则模拟「模型决定调工具」，好处是整个循环无网络、2 秒跑完。

    换成真模型只改这一个类——这正是 Harness 的价值：模型可换，循环不变。
    """

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResp:
        await asyncio.sleep(0.05)                       # 假装有网络延迟
        already = any(m.get("role") == "tool" for m in messages)

        if not already and tools:
            # 第 1 轮：决定先查知识库。真模型在这里是自主选择，
            # 这里用标题当 query 硬编码，因为要演示的重点是循环不是选词。
            user_text = next(m["content"] for m in messages if m["role"] == "user")
            m = re.search(r"标题：(.+)", user_text)
            query = m.group(1).strip() if m else user_text[:30]
            return LLMResp(tool_calls=[ToolCall("search_knowledge", {"query": query})])

        # 第 2 轮：看到工具结果，给最终答案
        payload = next((m["content"] for m in reversed(messages) if m.get("role") == "tool"), "[]")
        hits = json.loads(payload)
        if not hits or "error" in str(hits)[:20]:
            return LLMResp(content=json.dumps({
                "problem_type": "unknown", "business_line": "", "confidence": 0.0,
                "need_human": True, "reason": "检索无结果，不做猜测",
            }, ensure_ascii=False))

        top = hits[0]
        return LLMResp(content=json.dumps({
            "problem_type": top.get("problem_type", "unknown"),
            "business_line": top.get("business_line", ""),
            "confidence": 0.4,
            "need_human": True,
            "reason": f"最高分命中 {top['doc_id']}（{top['score']}），"
                      f"但该文档的处置前提与工单描述不完全一致，证据不足以给确定结论",
        }, ensure_ascii=False))


KNOWLEDGE = [
    Doc("kb-ota-01",
        "OTA 升级失败排查：升级过程中断电或存储不足会导致升级包校验失败，表现为开机卡 logo。"
        "处理：重新下载升级包，确认剩余空间大于 2GB，重试升级。",
        "business_doc", 0.9,
        {"problem_type": "update_failed", "business_line": "系统升级"}),
    Doc("kb-wifi-01",
        "WiFi 连接失败排查：确认路由器 2.4G 频段开启，密码无特殊字符，"
        "尝试忘记网络后重连，检查 MAC 地址是否被过滤。",
        "business_doc", 0.85,
        {"problem_type": "network_error", "business_line": "系统设置"}),
    Doc("user-20261120",
        "用户反馈：升级到 3.2 之后 WiFi 连不上，重启无效，家里其他设备正常。最后换路由器解决。",
        "user_supplement", 1.0,
        {"problem_type": "network_error", "business_line": "系统设置"}),
]

TICKET = {
    "no": "WO-DEMO-001",
    "title": "升级到3.2后连不上家里WiFi",
    "content": "孩子用的学习机昨天自动升级到3.2版本，今天早上开机后一直显示WiFi连接失败，"
               "家里其他设备都正常。重启过机器也不行，孩子明天要上课，急！",
    "model": "hm-pad X10",
    "version": "3.2.0",
}


async def main() -> None:
    index = VectorIndex()
    for d in KNOWLEDGE:
        index.add(d)

    harness = Harness(MockLLM(), build_tools(index), max_rounds=4, timeout=10.0)
    agent = TicketAgent(harness)

    print("=" * 64)
    print("最小 Harness + Agent + RAG 演示")
    print("=" * 64)
    print(f"\n工单 {TICKET['no']}｜{TICKET['title']}\n")
    print("— Harness 循环开始 —")

    out = await agent.run(TICKET)

    print("— Harness 循环结束 —\n")
    print(f"[结果] mode={out.mode}  rounds={out.rounds}  tool_calls={out.tool_calls}")
    print(json.dumps(out.data, ensure_ascii=False, indent=2))

    print("\n" + "-" * 64)
    print("不经模型的原始检索排序（用来验证分数是算出来的，不是编的）：")
    for s, d in hybrid_search(index, TICKET["title"] + TICKET["content"], top_k=3):
        print(f"  {s:+.4f}  {d.doc_id:<16} {d.doc_type:<16} {d.text[:26]}…")


if __name__ == "__main__":
    asyncio.run(main())
