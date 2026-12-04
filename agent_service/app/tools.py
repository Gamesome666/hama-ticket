"""Harness 工具箱：向量检索 / 图谱查询 / 工单查询 / 技能加载 / 转人工。"""
from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import select
from sqlalchemy.orm import Session

from agent_service.app.graphrag import get_graph_store
from agent_service.app.harness import Tool
from agent_service.app.retrieval import get_retriever
from agent_service.app.skills import get_skill_registry
from common.models import KnowledgeChunk, KnowledgeDoc, Ticket
from common.ontology import name_of


def build_tools(db: Session, snapshot: Dict[str, Any], stage: str) -> List[Tool]:
    graph = get_graph_store()
    registry = get_skill_registry()

    def vector_search(args: Dict[str, Any]) -> Dict[str, Any]:
        query = str(args.get("query") or snapshot.get("title") or "")
        top_k = int(args.get("top_k") or 5)
        doc_types = args.get("doc_types")
        hits = get_retriever().store.search(query, top_k=top_k, doc_types=set(doc_types) if doc_types else None, db=db)
        return {
            "hits": [
                {
                    "doc_id": e.doc_id,
                    "type": e.doc_type,
                    "title": e.title,
                    "snippet": e.text[:400],
                    "score": score,
                }
                for e, score in hits
            ]
        }

    def graph_query(args: Dict[str, Any]) -> Dict[str, Any]:
        codes = args.get("codes") or [snapshot.get("business_line"), snapshot.get("problem_type")]
        depth = int(args.get("depth") or 2)
        return graph.neighbors(db, [c for c in codes if c], depth=depth)

    def ticket_query(args: Dict[str, Any]) -> Dict[str, Any]:
        """同业务线/同问题类别的历史工单摘要（只读、脱敏字段取自工单表）。"""
        limit = int(args.get("limit") or 5)
        stmt = select(Ticket)
        if args.get("business_line"):
            stmt = stmt.where(Ticket.business_line == args["business_line"])
        if args.get("problem_type"):
            stmt = stmt.where(Ticket.problem_type == args["problem_type"])
        stmt = stmt.order_by(Ticket.id.desc()).limit(limit)
        rows = db.execute(stmt).scalars().all()
        return {
            "tickets": [
                {
                    "ticket_no": t.ticket_no,
                    "title": t.title,
                    "status": t.status,
                    "resolution": (t.resolution_note or "")[:200],
                    "business_line": name_of(t.business_line) or t.business_line,
                    "problem_type": name_of(t.problem_type) or t.problem_type,
                }
                for t in rows
            ]
        }

    def load_skill(args: Dict[str, Any]) -> Dict[str, Any]:
        slug = str(args.get("slug") or "")
        body = registry.body(slug, stage)
        return {"slug": slug, "found": bool(body), "body": body[:4000]}

    def request_human(args: Dict[str, Any]) -> Dict[str, Any]:
        reason = str(args.get("reason") or "信息不足")
        return {"handoff": True, "reason": reason, "queue": "customer_service"}

    def knowledge_doc(args: Dict[str, Any]) -> Dict[str, Any]:
        doc_id = int(args.get("doc_id") or 0)
        doc = db.get(KnowledgeDoc, doc_id)
        if doc is None:
            return {"error": "doc not found"}
        chunks = db.execute(select(KnowledgeChunk).where(KnowledgeChunk.doc_id == doc_id)).scalars().all()
        return {
            "title": doc.title,
            "doc_type": doc.doc_type,
            "content": "\n".join(c.text for c in chunks)[:4000],
        }

    return [
        Tool(
            "vector_search",
            "在知识库里做语义检索（业务文档/历史工单经验）。",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "top_k": {"type": "integer"},
                    "doc_types": {"type": "array", "items": {"type": "string"}},
                },
            },
            vector_search,
        ),
        Tool(
            "graph_query",
            "查询业务本体图：返回实体与关系（问题类别/业务线/模块/版本/方案模式）。",
            {
                "type": "object",
                "properties": {
                    "codes": {"type": "array", "items": {"type": "string"}},
                    "depth": {"type": "integer"},
                },
            },
            graph_query,
        ),
        Tool(
            "ticket_query",
            "查询同业务线或同问题类别的历史工单与处理结果。",
            {
                "type": "object",
                "properties": {
                    "business_line": {"type": "string"},
                    "problem_type": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
            ticket_query,
        ),
        Tool(
            "load_skill",
            "按 slug 加载技能正文（SKILL.md）。需要详细处理规范时调用。",
            {"type": "object", "properties": {"slug": {"type": "string"}}},
            load_skill,
        ),
        Tool(
            "read_knowledge_doc",
            "读取指定知识文档全文（向量检索命中后按需展开）。",
            {"type": "object", "properties": {"doc_id": {"type": "integer"}}},
            knowledge_doc,
        ),
        Tool(
            "request_human",
            "证据不足或问题超出知识边界时，标记转人工处理（宁可转人工，不可误导用户）。",
            {"type": "object", "properties": {"reason": {"type": "string"}}},
            request_human,
        ),
    ]
