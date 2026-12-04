"""GraphRAG：业务本体图（SQLite 账本 + 可选 Neo4j 镜像）。

核心约定（来自文章）：
- 6 类实体：业务线 / 问题类别 / 功能模块 / 设备型号 / 版本 / 解决方案模式
- 5 类关系：出现于 / 属于 / 涉及 / 适用版本 / 复用
- 以「问题类别」为枢纽，`出现于` 边直连问题与业务线，用于发现跨业务线反复出现的 Bug
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from common.config import settings
from common.db import session_scope
from common.models import OntologyAudit, OntologyEntity, OntologyRelation, OntologyType
from common.ontology import RELATION_LABELS, normalize_code

log = logging.getLogger("hm.graphrag")

REL_APPEARS_IN = "APPEARS_IN"
REL_BELONGS_TO = "BELONGS_TO"
REL_INVOLVES_MODULE = "INVOLVES_MODULE"
REL_OCCURS_ON = "OCCURS_ON"
REL_APPLIES_TO_VERSION = "VERSION_RELATED"
REL_REUSES_PATTERN = "SOLVED_BY"


class GraphStore:
    def __init__(self) -> None:
        self.backend = "neo4j" if settings.neo4j_uri else "sqlite"
        self._neo4j_tried = False
        self._driver = None
        self.queries = 0
        self._mirror_signature: Optional[tuple] = None
        self._mirror_report: Dict[str, Any] = {"status": "idle"}
        self._count_cache: Optional[tuple] = None

    # ------------------------------------------------------------------ #
    # Neo4j 镜像（可选，失败即降级，不影响主流程）
    # ------------------------------------------------------------------ #
    def _neo_driver(self):
        if self.backend != "neo4j" or self._neo4j_tried:
            return self._driver
        self._neo4j_tried = True
        try:
            from neo4j import GraphDatabase

            self._driver = GraphDatabase.driver(
                settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
            )
            self._driver.verify_connectivity()
            log.info("GraphRAG 使用 Neo4j：%s", settings.neo4j_uri)
        except Exception as exc:
            log.warning("Neo4j 不可用，GraphRAG 降级 SQLite 账本：%s", exc)
            self._driver = None
            self.backend = "sqlite"
        return self._driver

    def sync_mirror(self, db: Session) -> None:
        """把账本灌进 Neo4j（幂等 MERGE）。

        注意：Neo4j 里的实体键是 **code**（`MERGE (n:Entity {code:$code})`），关系必须先
        把 from/to 的实体 id 映射回 code 再 MATCH —— 早期版本直接把 id 当 code 传，
        结果是「实体全有、关系全 0」，看起来同步成功其实是静默丢边。
        """
        driver = self._neo_driver()
        if driver is None:
            return
        try:
            entities = db.execute(select(OntologyEntity)).scalars().all()
            code_by_id = {e.id: e.code for e in entities}
            with driver.session() as sess:
                for ent in entities:
                    sess.run(
                        "MERGE (n:Entity {code:$code}) "
                        "SET n.type=$type, n.name=$name, n.status=$status",
                        code=ent.code,
                        type=ent.type_code,
                        name=ent.name,
                        status=ent.status,
                    )
                rels = db.execute(select(OntologyRelation)).scalars().all()
                synced = 0
                for rel in rels:
                    a = code_by_id.get(rel.from_entity_id)
                    b = code_by_id.get(rel.to_entity_id)
                    if not a or not b:
                        continue
                    sess.run(
                        "MATCH (a:Entity {code:$a}), (b:Entity {code:$b}) "
                        "MERGE (a)-[r:REL {type:$t}]->(b) SET r.weight=$w, r.source=$s",
                        a=a,
                        b=b,
                        t=rel.relation_code,
                        w=rel.weight,
                        s=rel.source,
                    )
                    synced += 1
            self._mirror_report = {"entities": len(entities), "relations": synced, "at": time.time()}
            self._count_cache = None  # 规模变了，下次 stats 重新数
            log.info("Neo4j 镜像同步完成：%s 实体 / %s 关系", len(entities), synced)
        except Exception as exc:  # pragma: no cover - 外部依赖
            log.warning("Neo4j 同步失败（继续用 SQLite）：%s", exc)

    def maybe_sync_mirror(self, db: Session) -> None:
        """按需同步：进程内一次 + 账本签名变化时补一次（写操作后调用，幂等）。"""
        driver = self._neo_driver()
        if driver is None:
            return
        try:
            entities = db.execute(select(func.count(OntologyEntity.id))).scalar() or 0
            relations = db.execute(select(func.count(OntologyRelation.id))).scalar() or 0
        except Exception:  # pragma: no cover - 统计失败不阻塞
            return
        signature = (entities, relations)
        if signature == self._mirror_signature:
            return
        self.sync_mirror(db)
        self._mirror_signature = signature

    def neo4j_counts(self, max_age: float = 5.0) -> Dict[str, Any]:
        """直接问 Neo4j 要规模（而不是拿关系库的数字冒充镜像规模）。

        `max_age` 秒内复用上一次结果：`/api/agent/status` 每次都会读 stats，
        每次都真去 Neo4j 数节点会让压测里的 status 打满 3 s 超时（实测 p95=3000ms）。
        """
        cached = self._count_cache
        if cached is not None and max_age > 0 and (time.time() - cached[0]) < max_age:
            return cached[1]
        driver = self._neo_driver()
        if driver is None:
            return {"available": False}
        try:
            with driver.session() as sess:
                nodes = sess.run("MATCH (n) RETURN count(n) AS c").single()["c"]
                rels = sess.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]
            info = {"available": True, "nodes": nodes, "relations": rels}
        except Exception as exc:  # pragma: no cover - 外部依赖
            info = {"available": False, "error": str(exc)[:200]}
        self._count_cache = (time.time(), info)
        return info

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def entities(self, db: Session) -> List[OntologyEntity]:
        return db.execute(select(OntologyEntity)).scalars().all()

    def by_code(self, db: Session) -> Dict[str, OntologyEntity]:
        return {e.code: e for e in self.entities(db)}

    def type_names(self, db: Session) -> Dict[str, str]:
        return {t.code: t.name for t in db.execute(select(OntologyType)).scalars().all()}

    def neighbors(self, db: Session, codes: Iterable[str], depth: int = 1) -> Dict[str, Any]:
        """多跳展开：给图谱页/推荐 Agent 用。

        真相源是关系库账本（SQL 逐跳展开，结果可复现）；Neo4j 是它的镜像，
        被查询前先确保镜像跟上（签名变化才重建），避免「图里查得到、Neo4j 里空着」。
        """
        self.maybe_sync_mirror(db)
        self.queries += 1
        entities = self.entities(db)
        by_id = {e.id: e for e in entities}
        code_to_id = {e.code: e.id for e in entities}
        frontier = {code_to_id[c] for c in codes if c in code_to_id}
        seen_nodes = set(frontier)
        seen_edges: List[Dict[str, Any]] = []
        rels = db.execute(select(OntologyRelation)).scalars().all()
        for _ in range(max(depth, 1)):
            next_frontier = set()
            for rel in rels:
                if rel.from_entity_id in frontier or rel.to_entity_id in frontier:
                    key = (rel.id)
                    if key in {e["id"] for e in seen_edges}:
                        continue
                    seen_edges.append(
                        {
                            "id": rel.id,
                            "relation": rel.relation_code,
                            "relation_label": RELATION_LABELS.get(rel.relation_code, rel.relation_code),
                            "source": by_id[rel.from_entity_id].code if rel.from_entity_id in by_id else "",
                            "target": by_id[rel.to_entity_id].code if rel.to_entity_id in by_id else "",
                            "weight": rel.weight,
                        }
                    )
                    next_frontier.update({rel.from_entity_id, rel.to_entity_id})
            seen_nodes |= next_frontier
            frontier = next_frontier - seen_nodes | next_frontier
        type_names = self.type_names(db)
        nodes = [
            {
                "id": by_id[i].code,
                "code": by_id[i].code,
                "name": by_id[i].name,
                "type": by_id[i].type_code,
                "type_label": type_names.get(by_id[i].type_code, by_id[i].type_code),
                "status": by_id[i].status,
                "source": by_id[i].source,
                "mention_count": by_id[i].mention_count,
            }
            for i in seen_nodes
            if i in by_id
        ]
        return {"nodes": nodes, "edges": seen_edges}

    def context_for(self, db: Session, business_line: str, problem_type: str) -> Dict[str, Any]:
        """推荐 Agent 用的图上下文：同类问题涉及哪些模块/版本/方案，是否跨业务线。"""
        self.queries += 1
        by_code = self.by_code(db)
        sub = self.neighbors(db, [c for c in (business_line, problem_type) if c], depth=2)
        modules, versions, patterns, lines = [], [], [], []
        for edge in sub["edges"]:
            other = edge["target"] if edge["source"] == problem_type else edge["source"]
            node = by_code.get(other)
            if node is None:
                continue
            bucket = {
                "function_module": modules,
                "app_version": versions,
                "solution_pattern": patterns,
                "business_line": lines,
            }.get(node.type_code)
            if bucket is not None and node.name not in bucket:
                bucket.append(node.name)
        siblings = [
            n["name"]
            for n in sub["nodes"]
            if n["type"] == "problem_category" and n["code"] != problem_type
        ]
        return {
            "business_line": by_code[business_line].name if business_line in by_code else business_line,
            "problem_type": by_code[problem_type].name if problem_type in by_code else problem_type,
            "modules": modules,
            "versions": versions,
            "patterns": patterns,
            "business_lines": lines,
            "sibling_problems": siblings[:6],
            "nodes": len(sub["nodes"]),
            "edges": len(sub["edges"]),
        }

    def cross_line_problems(self, db: Session) -> List[Dict[str, Any]]:
        """跨业务线反复出现的问题（大屏 / 图谱洞察）。"""
        by_id = {e.id: e for e in self.entities(db)}
        rels = db.execute(select(OntologyRelation).where(OntologyRelation.relation_code == REL_APPEARS_IN)).scalars().all()
        lines_by_problem: Dict[int, List[str]] = defaultdict(list)
        for rel in rels:
            src, dst = by_id.get(rel.from_entity_id), by_id.get(rel.to_entity_id)
            if not src or not dst:
                continue
            if src.type_code == "problem_category" and dst.type_code == "business_line":
                lines_by_problem[src.id].append(dst.name)
        out = []
        for pid, lines in lines_by_problem.items():
            uniq = sorted(set(lines))
            if len(uniq) >= 2:
                out.append(
                    {
                        "problem_code": by_id[pid].code,
                        "problem_name": by_id[pid].name,
                        "business_lines": uniq,
                        "count": len(uniq),
                    }
                )
        return sorted(out, key=lambda x: -x["count"])

    def search(self, db: Session, keyword: str, limit: int = 20) -> List[Dict[str, Any]]:
        kw = (keyword or "").strip().lower()
        rows = self.entities(db)
        type_names = self.type_names(db)
        hits = []
        for ent in rows:
            haystack = f"{ent.name} {ent.code}".lower()
            if not kw or kw in haystack:
                hits.append(
                    {
                        "code": ent.code,
                        "name": ent.name,
                        "type": ent.type_code,
                        "type_label": type_names.get(ent.type_code, ent.type_code),
                        "mention_count": ent.mention_count,
                    }
                )
        return hits[:limit]

    # ------------------------------------------------------------------ #
    # 写入 / 自动发现
    # ------------------------------------------------------------------ #
    def upsert_entity(
        self,
        db: Session,
        type_code: str,
        code: str,
        name: str,
        props: Optional[Dict[str, Any]] = None,
        source: str = "manual",
    ) -> OntologyEntity:
        code = normalize_code(code) or code
        ent = db.execute(
            select(OntologyEntity).where(OntologyEntity.type_code == type_code, OntologyEntity.code == code)
        ).scalar_one_or_none()
        if ent is None:
            ent = OntologyEntity(type_code=type_code, code=code, name=name, props=props or {}, source=source)
            db.add(ent)
            db.flush()
        else:
            ent.name = name or ent.name
            if props:
                merged = dict(ent.props or {})
                merged.update(props)
                ent.props = merged
        return ent

    def link(self, db: Session, rel_code: str, from_id: int, to_id: int, weight: float = 1.0, source: str = "manual") -> OntologyRelation:
        rel = db.execute(
            select(OntologyRelation).where(
                OntologyRelation.relation_code == rel_code,
                OntologyRelation.from_entity_id == from_id,
                OntologyRelation.to_entity_id == to_id,
            )
        ).scalar_one_or_none()
        if rel is None:
            rel = OntologyRelation(
                relation_code=rel_code, from_entity_id=from_id, to_entity_id=to_id, weight=weight, source=source
            )
            db.add(rel)
            db.flush()
        return rel

    def audit(
        self,
        db: Session,
        action: str,
        target_kind: str,
        target_id: Optional[int],
        summary: str,
        actor_id: Optional[int] = None,
        actor_name: str = "system",
        before: Optional[Dict[str, Any]] = None,
        after: Optional[Dict[str, Any]] = None,
    ) -> None:
        db.add(
            OntologyAudit(
                actor_id=actor_id,
                actor_name=actor_name,
                action=action,
                target_kind=target_kind,
                target_id=target_id,
                summary=summary[:255],
                before=before or {},
                after=after or {},
            )
        )

    def discover_problem(
        self,
        db: Session,
        name: str,
        business_line: str = "",
        evidence: str = "",
        actor_name: str = "agent:classify",
    ) -> Optional[OntologyEntity]:
        """新问题类别自动登记（半自动：只新增实体 + 挂到业务线，不覆盖已有口径）。"""
        name = (name or "").strip()
        if not name or len(name) < 2:
            return None
        code = normalize_code(name)
        existing = db.execute(
            select(OntologyEntity).where(OntologyEntity.type_code == "problem_category", OntologyEntity.code == code)
        ).scalar_one_or_none()
        if existing is not None:
            existing.mention_count = (existing.mention_count or 0) + 1
            return None
        ent = self.upsert_entity(
            db,
            "problem_category",
            code,
            name,
            props={"discovered_from": evidence[:200]},
            source="auto_discovered",
        )
        if business_line:
            line = db.execute(
                select(OntologyEntity).where(
                    OntologyEntity.type_code == "business_line", OntologyEntity.code == business_line
                )
            ).scalar_one_or_none()
            if line is not None:
                self.link(db, REL_APPEARS_IN, ent.id, line.id, weight=0.6, source="auto_discovered")
        self.audit(
            db,
            "discover",
            "entity",
            ent.id,
            f"自动发现新问题类别：{name}",
            actor_name=actor_name,
            after={"code": code, "name": name, "business_line": business_line},
        )
        return ent

    # ------------------------------------------------------------------ #
    def payload(self, db: Session, focus: str = "", limit: int = 120) -> Dict[str, Any]:
        """图谱页数据：节点+边+类型统计。"""
        entities = self.entities(db)
        type_names = self.type_names(db)
        if focus:
            sub = self.neighbors(db, [focus], depth=2)
            return sub
        rels = db.execute(select(OntologyRelation)).scalars().all()
        by_id = {e.id: e for e in entities}
        nodes = [
            {
                "id": e.code,
                "code": e.code,
                "name": e.name,
                "type": e.type_code,
                "type_label": type_names.get(e.type_code, e.type_code),
                "status": e.status,
                "source": e.source,
                "mention_count": e.mention_count,
            }
            for e in entities[: limit * 4]
        ]
        edges = [
            {
                "id": r.id,
                "relation": r.relation_code,
                "relation_label": RELATION_LABELS.get(r.relation_code, r.relation_code),
                "source": by_id[r.from_entity_id].code if r.from_entity_id in by_id else "",
                "target": by_id[r.to_entity_id].code if r.to_entity_id in by_id else "",
                "weight": r.weight,
            }
            for r in rels[: limit * 8]
        ]
        type_stats: Dict[str, int] = defaultdict(int)
        for e in entities:
            type_stats[e.type_code] += 1
        return {
            "nodes": nodes,
            "edges": edges,
            "type_stats": [
                {"type": code, "label": type_names.get(code, code), "count": cnt}
                for code, cnt in type_stats.items()
            ],
            "backend": self.backend,
        }


    def stats(self) -> Dict[str, Any]:
        """运行状态（不查库也能看的元信息 + 可查时的规模统计）。

        `entities` / `relations` 是**关系库账本**的数量；Neo4j 镜像的规模单独放在
        `neo4j_mirror` 里，两者不再混用 —— 之前直接把账本数字报成 backend=neo4j 的规模，
        镜像空着也显示 38/47，属于自欺。
        """
        info: Dict[str, Any] = {"backend": self.backend, "neo4j": bool(self._driver)}
        try:
            with session_scope() as db:
                info["entities"] = db.execute(select(func.count(OntologyEntity.id))).scalar() or 0
                info["relations"] = db.execute(select(func.count(OntologyRelation.id))).scalar() or 0
                info["auto_discovered"] = (
                    db.execute(
                        select(func.count(OntologyEntity.id)).where(OntologyEntity.source == "auto_discovered")
                    ).scalar()
                    or 0
                )
                self.maybe_sync_mirror(db)
        except Exception as exc:  # 统计失败不影响主链路
            info["error"] = str(exc)[:200]
        info["neo4j_mirror"] = self.neo4j_counts() if self.backend == "neo4j" else {"available": False}
        info["mirror_sync"] = self._mirror_report
        return info


_store: Optional[GraphStore] = None


def get_graph_store() -> GraphStore:
    global _store
    if _store is None:
        _store = GraphStore()
    return _store
