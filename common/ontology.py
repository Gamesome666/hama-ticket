"""业务本体定义（GraphRAG）。

6 类实体：
  business_line      业务线（拍照搜题 / 视频课程 / AI 辅导 …）
  problem_category   问题类别（枢纽实体）
  function_module    功能模块
  device_model       设备型号
  app_version        应用版本
  solution_pattern   解决方案模式

5 类关系：
  出现于   problem_category -> business_line      （核心边）
  涉及模块 problem_category -> function_module
  发生于   problem_category -> device_model
  版本相关 problem_category -> app_version
  采纳方案 problem_category -> solution_pattern
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class TypeDef:
    code: str
    name: str
    kind: str  # entity / relation
    description: str


ENTITY_TYPES: List[TypeDef] = [
    TypeDef("business_line", "业务线", "entity", "学习机对外售卖/运营的业务线，如拍照搜题、视频课程"),
    TypeDef("problem_category", "问题类别", "entity", "问题分类枢纽，所有关系围绕它展开"),
    TypeDef("function_module", "功能模块", "entity", "学习机 App 内的功能模块，如相机、播放器、错题本"),
    TypeDef("device_model", "设备型号", "entity", "硬件型号，如 hm-pad X1 / X2 / Pro"),
    TypeDef("app_version", "应用版本", "entity", "学习机 App 版本号，用于判断已知问题是否已修复"),
    TypeDef("solution_pattern", "解决方案模式", "entity", "可复用的处置方案模板（升级指引、清缓存、转人工…）"),
]

RELATION_TYPES: List[TypeDef] = [
    TypeDef("APPEARS_IN", "出现于", "relation", "问题类别归属的业务线（核心边）"),
    TypeDef("INVOLVES_MODULE", "涉及模块", "relation", "问题类别涉及的 App 功能模块"),
    TypeDef("OCCURS_ON", "发生于", "relation", "问题类别出现的设备型号"),
    TypeDef("VERSION_RELATED", "版本相关", "relation", "问题类别与版本的关联（已知问题/已修复版本）"),
    TypeDef("SOLVED_BY", "采纳方案", "relation", "问题类别对应的解决方案模式"),
]

ALL_TYPES: List[TypeDef] = ENTITY_TYPES + RELATION_TYPES

# code -> 中文名，前端/Agent 输出统一从这里取，避免各处手写标签
TYPE_LABELS: Dict[str, str] = {t.code: t.name for t in ALL_TYPES}
ENTITY_TYPE_LABELS: Dict[str, str] = {t.code: t.name for t in ENTITY_TYPES}
RELATION_LABELS: Dict[str, str] = {t.code: t.name for t in RELATION_TYPES}

# --------------------------------------------------------------------------- #
# 静态实例清单（可被本体管理页增删改，也可由 Agent 自动发现登记）
# --------------------------------------------------------------------------- #
STATIC_ENTITIES: Dict[str, List[Tuple[str, str, dict]]] = {
    "business_line": [
        ("photo_search", "拍照搜题", {"owner": "内容运营-搜题组"}),
        ("video_course", "视频课程", {"owner": "内容运营-课程组"}),
        ("ai_tutor", "AI 辅导", {"owner": "内容运营-AI组"}),
        ("mistake_book", "错题本", {"owner": "内容运营-题库组"}),
        ("study_plan", "学习计划", {"owner": "内容运营-学情组"}),
        ("parent_control", "家长管控", {"owner": "内容运营-家长端"}),
    ],
    "problem_category": [
        ("crash_on_launch", "拍照闪退", {"severity": "P1"}),
        ("ocr_misjudge", "批改误判", {"severity": "P1"}),
        ("video_stutter", "视频卡顿", {"severity": "P2"}),
        ("record_lost", "学习记录丢失", {"severity": "P1"}),
        ("login_failed", "登录失败", {"severity": "P2"}),
        ("payment_issue", "支付问题", {"severity": "P1"}),
        ("sync_failed", "多端同步失败", {"severity": "P2"}),
        ("audio_issue", "声音异常", {"severity": "P3"}),
        ("battery_drain", "耗电异常", {"severity": "P3"}),
        ("update_failed", "升级失败", {"severity": "P2"}),
    ],
    "function_module": [
        ("camera", "相机/拍照", {}),
        ("ocr_engine", "OCR 批改引擎", {}),
        ("video_player", "视频播放器", {}),
        ("account", "账号中心", {}),
        ("payment", "支付收银台", {}),
        ("cloud_sync", "云同步服务", {}),
        ("audio", "音频输出", {}),
        ("power", "电源管理", {}),
        ("ota", "OTA 升级", {}),
    ],
    "device_model": [
        ("hm_pad_x1", "hm-pad X1", {"release": "2023-09"}),
        ("hm_pad_x2", "hm-pad X2", {"release": "2024-06"}),
        ("hm_pad_pro", "hm-pad Pro", {"release": "2025-03"}),
    ],
    "app_version": [
        ("v5_2_0", "5.2.0", {"status": "old"}),
        ("v5_3_0", "5.3.0", {"status": "old"}),
        ("v5_4_0", "5.4.0", {"status": "current"}),
        ("v5_5_0", "5.5.0", {"status": "beta"}),
    ],
    "solution_pattern": [
        ("upgrade_guide", "升级到最新版本", {"type": "self_service"}),
        ("clear_cache", "清理缓存并重启", {"type": "self_service"}),
        ("relogin", "重新登录/重置密码", {"type": "self_service"}),
        ("check_caps_lock", "检查键盘大小写与输入法", {"type": "self_service"}),
        ("manual_repair", "转产研人工排查", {"type": "human"}),
        ("device_replace", "设备换机/维修", {"type": "human"}),
    ],
}

STATIC_RELATIONS: List[Tuple[str, str, str, float]] = [
    # (relation_code, from_code, to_code, weight)
    ("APPEARS_IN", "crash_on_launch", "photo_search", 1.0),
    ("APPEARS_IN", "ocr_misjudge", "photo_search", 1.0),
    ("APPEARS_IN", "video_stutter", "video_course", 1.0),
    ("APPEARS_IN", "record_lost", "study_plan", 1.0),
    ("APPEARS_IN", "record_lost", "mistake_book", 0.8),
    ("APPEARS_IN", "login_failed", "parent_control", 0.7),
    ("APPEARS_IN", "payment_issue", "video_course", 0.9),
    ("APPEARS_IN", "sync_failed", "mistake_book", 1.0),
    ("APPEARS_IN", "audio_issue", "video_course", 0.8),
    ("APPEARS_IN", "battery_drain", "video_course", 0.6),
    ("APPEARS_IN", "update_failed", "ai_tutor", 0.5),
    ("INVOLVES_MODULE", "crash_on_launch", "camera", 1.0),
    ("INVOLVES_MODULE", "ocr_misjudge", "ocr_engine", 1.0),
    ("INVOLVES_MODULE", "video_stutter", "video_player", 1.0),
    ("INVOLVES_MODULE", "record_lost", "cloud_sync", 0.9),
    ("INVOLVES_MODULE", "login_failed", "account", 1.0),
    ("INVOLVES_MODULE", "payment_issue", "payment", 1.0),
    ("INVOLVES_MODULE", "sync_failed", "cloud_sync", 1.0),
    ("INVOLVES_MODULE", "audio_issue", "audio", 1.0),
    ("INVOLVES_MODULE", "battery_drain", "power", 1.0),
    ("INVOLVES_MODULE", "update_failed", "ota", 1.0),
    ("OCCURS_ON", "crash_on_launch", "hm_pad_x1", 0.9),
    ("OCCURS_ON", "crash_on_launch", "hm_pad_x2", 0.7),
    ("OCCURS_ON", "video_stutter", "hm_pad_x1", 0.8),
    ("OCCURS_ON", "record_lost", "hm_pad_pro", 0.6),
    ("OCCURS_ON", "battery_drain", "hm_pad_x2", 0.5),
    ("VERSION_RELATED", "crash_on_launch", "v5_2_0", 1.0),
    ("VERSION_RELATED", "ocr_misjudge", "v5_3_0", 0.9),
    ("VERSION_RELATED", "video_stutter", "v5_3_0", 0.7),
    ("VERSION_RELATED", "update_failed", "v5_5_0", 0.8),
    ("SOLVED_BY", "crash_on_launch", "upgrade_guide", 1.0),
    ("SOLVED_BY", "ocr_misjudge", "upgrade_guide", 0.9),
    ("SOLVED_BY", "video_stutter", "clear_cache", 0.8),
    ("SOLVED_BY", "record_lost", "relogin", 0.7),
    ("SOLVED_BY", "login_failed", "check_caps_lock", 0.8),
    ("SOLVED_BY", "payment_issue", "manual_repair", 0.9),
    ("SOLVED_BY", "update_failed", "manual_repair", 0.8),
]

# 已知问题（旧版本 bug 已在新版本修复）：命中即建议升级关单
KNOWN_ISSUES: Dict[str, dict] = {
    "crash_on_launch": {
        "fixed_in": "5.4.0",
        "note": "5.2.0 上拍照模块初始化竞态导致闪退，5.4.0 已修复",
        "pattern": "upgrade_guide",
    },
    "ocr_misjudge": {
        "fixed_in": "5.4.0",
        "note": "5.3.0 的 OCR 模型对连笔字误判率偏高，5.4.0 换模型后修复",
        "pattern": "upgrade_guide",
    },
    "video_stutter": {
        "fixed_in": "5.4.0",
        "note": "5.3.0 播放器硬解切换逻辑缺陷，5.4.0 修复；老设备可先清缓存",
        "pattern": "clear_cache",
    },
}

# AI 分类 → 受理角色（role_routing 表默认种子）
DEFAULT_ROLE_ROUTING: List[dict] = [
    {"business_line": "photo_search", "problem_type": "crash_on_launch", "target_role": "content_ops", "target_team": "内容运营-搜题组", "priority": 10},
    {"business_line": "photo_search", "problem_type": "ocr_misjudge", "target_role": "content_ops", "target_team": "内容运营-搜题组", "priority": 10},
    {"business_line": "video_course", "problem_type": "video_stutter", "target_role": "content_ops", "target_team": "内容运营-课程组", "priority": 10},
    {"business_line": "video_course", "problem_type": "payment_issue", "target_role": "ops", "target_team": "交易运维组", "priority": 10},
    {"business_line": "study_plan", "problem_type": "record_lost", "target_role": "dev", "target_team": "学情研发组", "priority": 10},
    {"business_line": "mistake_book", "problem_type": "sync_failed", "target_role": "dev", "target_team": "题库研发组", "priority": 10},
    {"business_line": "parent_control", "problem_type": "login_failed", "target_role": "customer_service", "target_team": "客服中心", "priority": 20},
    {"business_line": "ai_tutor", "problem_type": "update_failed", "target_role": "dev", "target_team": "客户端研发组", "priority": 10},
    {"business_line": "*", "problem_type": "battery_drain", "target_role": "ops", "target_team": "硬件运维组", "priority": 50},
    {"business_line": "*", "problem_type": "*", "target_role": "dev", "target_team": "产研支撑组", "priority": 999},
]

ROLE_LABELS = {
    "admin": "管理员",
    "customer_service": "客服",
    "content_ops": "内容运营",
    "dev": "产研",
    "ops": "运维",
}


def all_entity_codes() -> Dict[str, str]:
    """code -> type_code"""
    out: Dict[str, str] = {}
    for type_code, items in STATIC_ENTITIES.items():
        for code, _name, _props in items:
            out[code] = type_code
    return out


def name_of(code: str) -> Optional[str]:
    for items in STATIC_ENTITIES.values():
        for c, name, _ in items:
            if c == code:
                return name
    return None


def normalize_code(raw: str) -> str:
    """把自然语言/中文名规整为实体 code；已是合法 code 则原样返回。"""
    if not raw:
        return ""
    text = raw.strip()
    if re.fullmatch(r"[a-z0-9_]{2,64}", text):
        return text
    for items in STATIC_ENTITIES.values():
        for code, name, _ in items:
            if text == name:
                return code
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "unknown"


def known_issue_for(problem_type: str, app_version: str) -> Optional[dict]:
    """判断是否「已知问题且当前版本低于修复版本」。"""
    info = KNOWN_ISSUES.get(problem_type)
    if not info:
        return None
    cur = (app_version or "").lstrip("vV")
    if not cur:
        return info
    try:
        cur_tuple = tuple(int(x) for x in cur.split(".")[:3])
        fixed_tuple = tuple(int(x) for x in info["fixed_in"].split(".")[:3])
    except ValueError:
        return info
    if cur_tuple < fixed_tuple:
        return info
    return None
