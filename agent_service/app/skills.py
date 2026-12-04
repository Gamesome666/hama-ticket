"""Skill：SKILL.md 的渐进加载 + 热更新。

- 一句话简介常驻 prompt；
- 正文按需加载（模型通过 `load_skill` 工具主动拉，或降级时按关键词自动挑 1~2 条）；
- 缓存 TTL 由 HM_AGENT_SKILL_CACHE_TTL 控制（默认 2s），发布后「下一单生效」。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from common.config import settings
from common.db import get_session_factory
from common.models import Skill

log = logging.getLogger("hm.skills")


class SkillRegistry:
    def __init__(self) -> None:
        self._cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._version = 0
        self.loads = 0

    # ------------------------------------------------------------------ #
    def invalidate(self) -> None:
        self._cache.clear()
        self._version += 1

    def _load(self, stage: str, db: Optional[Session] = None) -> List[Dict[str, Any]]:
        now = time.monotonic()
        cached = self._cache.get(stage)
        if cached and now - cached[0] < settings.agent_skill_cache_ttl:
            return cached[1]
        own = db is None
        session = db or get_session_factory()()
        try:
            rows = (
                session.execute(
                    select(Skill).where(Skill.stage == stage, Skill.status == "published").order_by(Skill.id)
                )
                .scalars()
                .all()
            )
            skills = [
                {
                    "slug": s.slug,
                    "name": s.name,
                    "description": s.description,
                    "body_md": s.body_md,
                    "version": s.version,
                }
                for s in rows
            ]
        finally:
            if own:
                session.close()
        self._cache[stage] = (now, skills)
        return skills

    # ------------------------------------------------------------------ #
    def summaries(self, stage: str) -> List[Dict[str, Any]]:
        """常驻上下文的一句话简介（不加载正文）。"""
        return [
            {"slug": s["slug"], "name": s["name"], "description": s["description"]}
            for s in self._load(stage)
        ]

    def body(self, slug: str, stage: Optional[str] = None) -> str:
        stages = [stage] if stage else ["extract", "recommend", "talktrack", "routing", "closure"]
        for st in stages:
            for skill in self._load(st):
                if skill["slug"] == slug:
                    self.loads += 1
                    return skill["body_md"]
        return ""

    def auto_load(self, stage: str, query: str, limit: int = 2) -> List[Dict[str, Any]]:
        """降级/无工具调用时，按关键词命中自动加载正文。"""
        q = (query or "").lower()
        scored = []
        for skill in self._load(stage):
            hay = f"{skill['name']} {skill['description']} {skill['body_md'][:400]}".lower()
            hits = sum(1 for kw in _keywords(hay) if kw in q)
            if hits:
                scored.append((hits, skill))
        scored.sort(key=lambda x: -x[0])
        picked = [s for _, s in scored[:limit]]
        if not picked:
            picked = self._load(stage)[:1]
        for skill in picked:
            self.loads += 1
        return picked

    def prompt_block(self, stage: str, loaded: Optional[List[Dict[str, Any]]] = None) -> str:
        summaries = self.summaries(stage)
        if not summaries:
            return ""
        lines = ["可用技能（渐进加载，需要时调用 load_skill 拉取正文）："]
        for s in summaries:
            lines.append(f"- {s['slug']}：{s['description'] or s['name']}")
        for skill in loaded or []:
            lines.append(f"\n### 已加载技能 {skill['slug']}（v{skill['version']}）\n{skill['body_md'][:1800]}")
        return "\n".join(lines)

    def tool_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "load_skill",
                "description": "按 slug 加载技能正文（SKILL.md）。系统提示里只有一句话简介，需要详细规则时再加载。",
                "parameters": {
                    "type": "object",
                    "properties": {"slug": {"type": "string", "description": "技能 slug"}},
                    "required": ["slug"],
                },
            },
        }

    def stats(self) -> dict:
        return {"cached_stages": len(self._cache), "version": self._version, "body_loads": self.loads}


def _keywords(text: str) -> List[str]:
    import re

    return [t for t in re.findall(r"[\u4e00-\u9fa5]{2,4}|[a-zA-Z_]{3,}", text) if len(t) >= 2]


_registry: Optional[SkillRegistry] = None


def get_skill_registry() -> SkillRegistry:
    global _registry
    if _registry is None:
        _registry = SkillRegistry()
    return _registry
