"""幂等种子数据：账号 / 值班 / 派单映射 / 本体图 / 技能 / 知识库 / 演示工单。

`ensure_seed(force=False)` 以 system_settings['seed_version'] 判重；重复启动不会重复插。
"""
from __future__ import annotations

import json
import logging
import random
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from common.db import session_scope
from common.models import (
    AgentMetricSnapshot,
    AgentRun,
    AgentStep,
    AIFeedback,
    DutyRoster,
    KnowledgeChunk,
    KnowledgeDoc,
    OntologyAudit,
    OntologyEntity,
    OntologyRelation,
    OntologyType,
    OperationLog,
    ProcessedEvent,
    RoleRouting,
    Skill,
    SkillVersion,
    SystemSetting,
    Ticket,
    TicketEvent,
    User,
)
from common.ontology import (
    DEFAULT_ROLE_ROUTING,
    ENTITY_TYPES,
    RELATION_TYPES,
    STATIC_ENTITIES,
    STATIC_RELATIONS,
    all_entity_codes,
)
from common.security import hash_password

log = logging.getLogger("hm.seed")

SEED_VERSION = "1.0.0"

USERS: List[dict] = [
    {"username": "admin", "password": "admin123", "display_name": "系统管理员", "role": "admin", "team": "平台组", "email": "admin@hm-pad.local"},
    {"username": "co01", "password": "co123456", "display_name": "李内容", "role": "content_ops", "team": "内容运营-搜题组", "email": "co01@hm-pad.local"},
    {"username": "cs01", "password": "cs123456", "display_name": "王客服", "role": "customer_service", "team": "客服中心", "email": "cs01@hm-pad.local"},
    {"username": "cs02", "password": "cs123456", "display_name": "赵客服", "role": "customer_service", "team": "客服中心", "email": "cs02@hm-pad.local"},
    {"username": "dev01", "password": "dev123456", "display_name": "陈产研", "role": "dev", "team": "客户端研发组", "email": "dev01@hm-pad.local"},
    {"username": "ops01", "password": "ops123456", "display_name": "周运维", "role": "ops", "team": "交易运维组", "email": "ops01@hm-pad.local"},
]

# 值班：团队 → 值班人 username
DUTY_TEAMS = {
    "内容运营-搜题组": "co01",
    "内容运营-课程组": "co01",
    "内容运营-AI组": "co01",
    "内容运营-题库组": "co01",
    "内容运营-学情组": "co01",
    "内容运营-家长端": "co01",
    "交易运维组": "ops01",
    "硬件运维组": "ops01",
    "学情研发组": "dev01",
    "题库研发组": "dev01",
    "客户端研发组": "dev01",
    "产研支撑组": "dev01",
    "客服中心": "cs01",
}

# 让「问题类别」在业务线之间形成多跳（跨业务线反复出现的 Bug 洞察依赖它）
EXTRA_APPEARS_IN = [
    ("login_failed", "photo_search", 0.4),
    ("login_failed", "video_course", 0.4),
    ("video_stutter", "ai_tutor", 0.3),
    ("record_lost", "video_course", 0.5),
    ("update_failed", "parent_control", 0.4),
    ("audio_issue", "ai_tutor", 0.5),
    ("ocr_misjudge", "mistake_book", 0.6),
    ("sync_failed", "study_plan", 0.5),
    ("payment_issue", "parent_control", 0.4),
    ("battery_drain", "ai_tutor", 0.3),
]

SKILLS: List[dict] = [
    {
        "slug": "known-issue-upgrade-guide",
        "name": "已知问题升级指引",
        "stage": "closure",
        "description": "命中已知问题（旧版本 bug 新版已修）时，用一句话升级指引关单，无需转产研",
        "body": """# 已知问题升级指引

## 适用
- 工单问题类别命中 `crash_on_launch` / `ocr_misjudge` / `video_stutter`
- 用户 App 版本低于修复版本（见知识库 known issues）

## 步骤
1. 核对 `app_version` 与修复版本，确认是「旧版本已修」而非新问题
2. 话术：先安抚 + 明确告知「该问题在 X.X.X 版本已修复」
3. 给出升级路径：设置 → 系统升级 → 检查更新（Wi-Fi 下进行）
4. 升级后仍复现 → 立刻转产研，附 `device_model + app_version + 复现步骤`

## 禁止
- 不许承诺「一定不再出现」
- 不许让用户自行刷机/降级
""",
        "changelog": "初版：沉淀 5.2/5.3 版本三个高频已知问题口径",
    },
    {
        "slug": "ocr-misjudge-triage",
        "name": "批改误判分诊",
        "stage": "extract",
        "description": "从用户描述里抽出题号、科目、拍摄条件，判断是模型误判还是拍摄质量问题",
        "body": """# 批改误判分诊

## 抽取要素
- 学段学科（小学/初中，语文/数学/英语）
- 题号与题型（选择题/填空/应用题）
- 拍摄条件（光线、倾斜、手写/印刷、连笔）
- 是否同一题多次误判

## 判定
- 拍摄模糊/倾斜 > 30°：先引导重拍，不算缺陷
- 印刷体、正常光线下稳定误判：模型问题 → 转产研并附截图
- 连笔手写误判率高：命中 5.3.0 已知问题 → 升级指引
""",
        "changelog": "初版",
    },
    {
        "slug": "solution-evidence-first",
        "name": "证据优先的方案生成",
        "stage": "recommend",
        "description": "方案必须逐条挂在检索证据上；没有证据只能给「转人工」",
        "body": """# 证据优先

## 规则
1. 每条建议必须标注证据来源：`业务文档` / `用户补充` / `历史工单`
2. 三路检索都没有命中 → 置信度上限 0.45，`needs_human=true`
3. 涉及支付/退款/账号安全 → 一律 `needs_human=true`，禁止自行给结论
4. 方案步骤 ≤ 5 步，每步一个动作，可被客服直接照读
""",
        "changelog": "初版：对齐 DPO「宁可转人工，不许误导用户」",
    },
    {
        "slug": "talk-track-tone",
        "name": "客服话术语气规范",
        "stage": "talktrack",
        "description": "客服可直接复制发送的话术：短句、给动作、不承诺、不甩锅",
        "body": """# 话术规范

## 结构
1. 一句共情（不复述用户原话）
2. 一句结论（是什么问题）
3. 一到两步操作（可照做）
4. 一句兜底（还不行怎么办）

## 语气
- 使用「您」，不用「亲」
- 不用技术黑话（如「竞态」「OOM」）
- 不超过 3 段，每段 ≤ 60 字
""",
        "changelog": "初版",
    },
    {
        "slug": "routing-hard-rules",
        "name": "派单硬规则",
        "stage": "routing",
        "description": "确定性派单：先按 (业务线,问题类别) 精确匹配，再通配，最后产研兜底",
        "body": """# 派单硬规则

1. 精确匹配 `role_routing` 中 (business_line, problem_type)
2. 未命中 → business_line='*' 的同问题类别规则
3. 未命中 → 全通配规则（产研支撑组）
4. 命中角色后，取 `duty_roster` 当天当班人；无人当班 → 保留 needs_human 并告警
5. 支付/账号安全类：永远同时 @运维
""",
        "changelog": "初版",
    },
]

BUSINESS_DOCS: List[dict] = [
    {
        "title": "拍照搜题模块常见问题排查手册",
        "business_line": "photo_search",
        "problem_type": "crash_on_launch",
        "doc_type": "business_doc",
        "content": """# 拍照搜题排查手册

## 闪退（crash_on_launch）
- 5.2.0 版本相机初始化存在竞态，冷启动后立即点拍照会闪退；5.4.0 已修复
- 临时规避：清后台 → 重新打开 → 等 2 秒再点拍照
- 5.4.0 以下用户统一引导升级

## 拍不清/无法对焦
- 检查镜头是否有指纹，建议擦拭
- 光线不足时开启台灯，避免背光
- 距离 20~30cm，尽量与桌面平行

## 识别不出题目
- 确认题目在取景框内且完整
- 手写连笔字识别率低，建议印刷体或工整书写
""",
    },
    {
        "title": "OCR 批改引擎误判判定标准",
        "business_line": "photo_search",
        "problem_type": "ocr_misjudge",
        "doc_type": "business_doc",
        "content": """# 批改误判判定标准

## 属于模型误判
- 印刷体、正常光线下，同一题稳定判错
- 答案明确唯一（如 3+5=8 被判错）

## 属于拍摄/书写问题
- 图片模糊、倾斜 > 30°、大面积阴影
- 连笔严重、涂改多

## 处理
- 模型误判：收集题目截图 + 学段学科，转产研
- 5.3.0 版本连笔误判率高，5.4.0 已换模型修复 → 升级指引
""",
    },
    {
        "title": "视频课程播放问题手册",
        "business_line": "video_course",
        "problem_type": "video_stutter",
        "doc_type": "business_doc",
        "content": """# 视频播放问题

## 卡顿
- 5.3.0 播放器硬解切换逻辑缺陷，切换清晰度时卡死；5.4.0 修复
- 老设备（X1）建议在设置里关闭「高清优先」
- 清理缓存：设置 → 存储 → 清理缓存（约释放 300MB）

## 声音异常
- 检查是否插入耳机/蓝牙音箱
- 设置 → 声音 → 关闭「课堂模式」下的静音策略
""",
    },
    {
        "title": "学习记录与云同步说明",
        "business_line": "study_plan",
        "problem_type": "record_lost",
        "doc_type": "business_doc",
        "content": """# 学习记录 / 云同步

## 记录丢失
- 先确认是否切换过账号（家长端多孩切换常见）
- 「我的 → 学习记录 → 同步」手动触发一次
- 退出重登可拉回云端记录；本地记录以最后一次同步为准

## 多端同步失败
- 检查 Wi-Fi 是否限制（校园网常拦截）
- 云同步服务维护窗口：每周三 02:00-03:00
""",
    },
    {
        "title": "账号与登录问题处理",
        "business_line": "parent_control",
        "problem_type": "login_failed",
        "doc_type": "business_doc",
        "content": """# 登录问题

## 密码错误
- 确认输入法大小写、是否开启全角
- 家长端与学习机端账号体系一致，可用手机号验证码登录

## 验证码收不到
- 检查是否被短信拦截
- 运营商延迟通常 60 秒内

## 账号被锁
- 连续 5 次错误锁定 15 分钟
- 涉及账号安全一律转人工核验，不在线改绑
""",
    },
    {
        "title": "支付与订单问题处理规范",
        "business_line": "video_course",
        "problem_type": "payment_issue",
        "doc_type": "business_doc",
        "content": """# 支付问题

## 已扣款未到账
- 先查订单状态（订单号/支付流水号）
- 30 分钟内多数为通道延迟，自动补单
- 超过 2 小时未到账：转交易运维，附支付流水号

## 重复扣款
- 严禁口头承诺退款时效
- 收集两笔流水号 → 转交易运维核实 → 由运维走退款流程
""",
    },
    {
        "title": "设备耗电与电源管理",
        "business_line": "video_course",
        "problem_type": "battery_drain",
        "doc_type": "business_doc",
        "content": """# 耗电异常

## 常见原因
- 后台持续录像/录音权限未关闭
- 屏幕亮度自动策略失效
- 5.3.0 待机唤醒频繁（已知问题，5.4.0 优化）

## 排查
1. 设置 → 电池 → 查看耗电排行
2. 关闭不必要的后台权限
3. 升级到 5.4.0 及以上
""",
    },
    {
        "title": "OTA 升级失败排查",
        "business_line": "ai_tutor",
        "problem_type": "update_failed",
        "doc_type": "business_doc",
        "content": """# 升级失败

## 常见错误
- 存储不足（需 ≥ 2GB 可用空间）
- 电量低于 30% 不允许升级
- 网络中断导致包校验失败（错误码 OTA-102）

## 处理
1. 清理空间、插电、连 Wi-Fi 重试
2. 仍失败：设置 → 系统 → 恢复出厂升级包（保留数据）
3. 连续失败 3 次转产研，附错误码与机型
""",
    },
]

HISTORY_CASES: List[dict] = [
    {
        "title": "案例：X1 冷启动闪退（已升级解决）",
        "business_line": "photo_search",
        "problem_type": "crash_on_launch",
        "content": "用户反馈打开拍照就退出，机型 hm-pad X1，版本 5.2.0。核对为已知问题，5.4.0 已修复。引导升级后回访正常，工单当天关单，未转产研。",
    },
    {
        "title": "案例：连笔字批改误判（升级解决）",
        "business_line": "photo_search",
        "problem_type": "ocr_misjudge",
        "content": "家长反馈孩子连笔写「答」被判定错题，版本 5.3.0。属 5.3.0 OCR 模型已知问题，5.4.0 已换模型。给出升级指引并说明重拍技巧，用户接受。",
    },
    {
        "title": "案例：切换清晰度卡死（清缓存+升级）",
        "business_line": "video_course",
        "problem_type": "video_stutter",
        "content": "用户看课程切 1080P 后卡住，版本 5.3.0，X1 机型。先清缓存缓解，再引导升级 5.4.0；关闭高清优先后流畅。",
    },
    {
        "title": "案例：家长端切换孩子后记录消失",
        "business_line": "study_plan",
        "problem_type": "record_lost",
        "content": "家长在两个孩子的账号间切换后看不到老大记录。实际是切换了学习档案，非数据丢失。指导在「家长端 → 孩子管理」切回，并手动同步一次，记录恢复。",
    },
    {
        "title": "案例：支付成功课程未解锁",
        "business_line": "video_course",
        "problem_type": "payment_issue",
        "content": "用户支付成功但课程未解锁，附支付流水号。核实为通道延迟，25 分钟后自动补单。已提醒客服不做退款承诺，只登记流水号转交易运维跟进。",
    },
]

# 演示工单：(标题, 正文, 来源, 优先级, 机型, 版本, 状态, 业务线, 问题类别, 置信度, 需人工, 摘要, AI方案, 话术, 是否采纳, 几天前)
TICKET_SEEDS: List[dict] = [
    {
        "title": "打开拍照搜题就闪退，孩子作业没法拍",
        "content": "一点拍照按钮 App 直接退出，重启也一样。设备是 hm-pad X1，系统里显示版本 5.2.0。孩子明天要交作业，急！",
        "source": "app", "priority": "high", "device": "hm_pad_x1", "version": "5.2.0",
        "status": "closed", "bl": "photo_search", "pt": "crash_on_launch",
        "conf": 0.94, "human": False, "adopted": True, "days": 6,
        "summary": "疑似 5.2.0 相机初始化竞态导致的冷启动闪退，5.4.0 已修复",
        "solution": ["确认版本低于 5.4.0", "引导升级到 5.4.0", "升级后回访确认"],
        "talk": "非常理解您着急，这个问题是 5.2.0 版本拍照模块的已知缺陷，5.4.0 已经修复。请您在 Wi-Fi 下进入「设置 → 系统升级 → 检查更新」升级，升级后重启再试一次。",
        "resolution": "已引导升级至 5.4.0，回访正常，关单",
    },
    {
        "title": "批改结果不对，3+5 判成错",
        "content": "孩子写的 3+5=8，拍上去批改说错了。字写得很工整，光线也够。版本 5.3.0。",
        "source": "phone", "priority": "high", "device": "hm_pad_x2", "version": "5.3.0",
        "status": "closed", "bl": "photo_search", "pt": "ocr_misjudge",
        "conf": 0.91, "human": False, "adopted": True, "days": 5,
        "summary": "印刷/工整手写仍稳定误判，命中 5.3.0 OCR 已知问题，5.4.0 已换模型",
        "solution": ["核对题目截图", "引导升级 5.4.0", "说明重拍技巧"],
        "talk": "给您添麻烦了。这个误判是 5.3.0 版本 OCR 模型的问题，5.4.0 已经更换模型修复。请您升级后再拍一次，拍摄时保持 20~30 厘米、尽量与桌面平行。",
        "resolution": "升级 5.4.0 后复测正常",
    },
    {
        "title": "看课程切换清晰度就卡死",
        "content": "看数学课，切到高清就转圈不动，退出去重进才好。hm-pad X1，5.3.0。",
        "source": "app", "priority": "normal", "device": "hm_pad_x1", "version": "5.3.0",
        "status": "resolved", "bl": "video_course", "pt": "video_stutter",
        "conf": 0.88, "human": False, "adopted": True, "days": 4,
        "summary": "5.3.0 播放器硬解切换缺陷，X1 老设备更明显；5.4.0 修复",
        "solution": ["清理缓存", "关闭高清优先", "升级 5.4.0"],
        "talk": "抱歉影响上课。请先到「设置 → 存储 → 清理缓存」，再到「设置 → 播放 → 关闭高清优先」，然后在 Wi-Fi 下升级到 5.4.0，切换清晰度就不会卡住了。",
        "resolution": "清缓存 + 升级后流畅",
    },
    {
        "title": "换了孩子账号后学习记录全没了",
        "content": "我在家长端切到老二，再切回老大，老大的学习记录空了。是不是数据丢了？",
        "source": "wechat", "priority": "high", "device": "hm_pad_pro", "version": "5.4.0",
        "status": "closed", "bl": "study_plan", "pt": "record_lost",
        "conf": 0.86, "human": False, "adopted": True, "days": 3,
        "summary": "切换学习档案导致看到的是另一个孩子的记录，非数据丢失",
        "solution": ["在家长端切回对应孩子", "手动触发一次云同步", "确认记录恢复"],
        "talk": "别担心，数据没有丢。您切到老二后看到的是老二的档案，请在「家长端 → 孩子管理」切回老大，再点「学习记录 → 同步」刷新一下就能看到。",
        "resolution": "切回档案并同步后恢复",
    },
    {
        "title": "支付成功了但课程还是锁着",
        "content": "刚买了秋季数学课，钱扣了，课程还是显示未购买。订单号 202611230001。",
        "source": "phone", "priority": "urgent", "device": "hm_pad_x2", "version": "5.4.0",
        "status": "processing", "bl": "video_course", "pt": "payment_issue",
        "conf": 0.72, "human": True, "adopted": False, "days": 2,
        "summary": "支付成功未解锁，需核对订单与支付流水，涉及资金不可自动结论",
        "solution": ["登记订单号与支付流水", "核实通道回调状态", "转交易运维跟进"],
        "talk": "已经收到您的订单号，我这边先帮您登记核实。涉及支付的订单需要运维同事核对流水，一般 2 小时内会有结果，请您稍等。",
        "resolution": "",
    },
    {
        "title": "登录一直提示密码错误",
        "content": "密码肯定是对的，输了好几遍都提示错误。是不是账号被锁了？",
        "source": "app", "priority": "normal", "device": "hm_pad_x1", "version": "5.4.0",
        "status": "pending_confirm", "bl": "parent_control", "pt": "login_failed",
        "conf": 0.79, "human": False, "adopted": True, "days": 1,
        "summary": "连续错误触发 15 分钟锁定，或输入法全角/大小写问题",
        "solution": ["确认输入法全角/大小写", "等待 15 分钟后重试", "用手机验证码登录"],
        "talk": "请先确认输入法没有开全角、大小写是否正确；如果连续输错 5 次会锁定 15 分钟，稍等再试。也可以直接用手机号验证码登录。",
        "resolution": "",
    },
    {
        "title": "待机一晚上掉电 30%",
        "content": "晚上充满，早上只剩 70%。后台也没开什么。X2，5.3.0。",
        "source": "app", "priority": "normal", "device": "hm_pad_x2", "version": "5.3.0",
        "status": "pending", "bl": "video_course", "pt": "battery_drain",
        "conf": 0.64, "human": True, "adopted": False, "days": 0,
        "summary": "疑似 5.3.0 待机唤醒频繁（已知问题，5.4.0 优化），需确认后台权限",
        "solution": ["查看电池耗电排行", "关闭后台录像/录音权限", "升级 5.4.0 观察"],
        "talk": "",
        "resolution": "",
    },
    {
        "title": "升级一直失败，提示 OTA-102",
        "content": "点了好几次升级都失败，提示 OTA-102。空间还有 1.2G。",
        "source": "web", "priority": "normal", "device": "hm_pad_pro", "version": "5.4.0",
        "status": "pending", "bl": "ai_tutor", "pt": "update_failed",
        "conf": 0.7, "human": True, "adopted": False, "days": 0,
        "summary": "OTA-102 为包校验失败，常见于存储不足或网络中断",
        "solution": ["清理至 2GB 以上空间", "插电连 Wi-Fi 重试", "连续失败 3 次转产研"],
        "talk": "",
        "resolution": "",
    },
    {
        "title": "课程没有声音，插耳机也没用",
        "content": "播放课程没声音，音量调到最大也没有，换耳机也不行。",
        "source": "phone", "priority": "normal", "device": "hm_pad_x1", "version": "5.4.0",
        "status": "processing", "bl": "video_course", "pt": "audio_issue",
        "conf": 0.68, "human": False, "adopted": False, "days": 1,
        "summary": "需排查课堂模式静音策略与音频通道占用",
        "solution": ["检查课堂模式静音", "重启音频服务", "仍无声转产研"],
        "talk": "",
        "resolution": "",
    },
    {
        "title": "错题本和手机端对不上",
        "content": "学习机上加的错题，手机家长端看不到，同步按钮点了也没用。",
        "source": "wechat", "priority": "normal", "device": "hm_pad_x2", "version": "5.4.0",
        "status": "pending", "bl": "mistake_book", "pt": "sync_failed",
        "conf": 0.75, "human": False, "adopted": False, "days": 2,
        "summary": "多端同步失败，需确认网络限制与同步服务状态",
        "solution": ["检查 Wi-Fi 是否拦截", "手动同步一次", "确认非维护窗口"],
        "talk": "",
        "resolution": "",
    },
    {
        "title": "家长管控时间设置不生效",
        "content": "设置了每天 1 小时，孩子还是能一直用。",
        "source": "app", "priority": "high", "device": "hm_pad_pro", "version": "5.3.0",
        "status": "closed", "bl": "parent_control", "pt": "login_failed",
        "conf": 0.61, "human": True, "adopted": False, "days": 5,
        "summary": "管控策略未下发，可能与 5.3.0 账号态异常有关，已转产研",
        "solution": ["确认家长端在线", "重新下发管控策略", "转产研排查"],
        "talk": "",
        "resolution": "产研定位为账号态过期，重新登录后策略正常",
    },
    {
        "title": "拍照搜题识别不出英语作文",
        "content": "拍英语作文整页，识别出来只有一半。",
        "source": "app", "priority": "low", "device": "hm_pad_x2", "version": "5.4.0",
        "status": "resolved", "bl": "photo_search", "pt": "crash_on_launch",
        "conf": 0.55, "human": False, "adopted": False, "days": 3,
        "summary": "整页长文本超出单次识别范围，建议分两次拍摄",
        "solution": ["分段拍摄", "保持页面平整", "避免阴影"],
        "talk": "整页作文一次识别容易截断，建议分上下两半各拍一次，拍的时候尽量压平页面、避开阴影。",
        "resolution": "分段拍摄后可识别",
    },
]


def _already_seeded(db: Session) -> bool:
    row = db.execute(select(SystemSetting).where(SystemSetting.key == "seed_version")).scalar_one_or_none()
    return bool(row and row.value == SEED_VERSION)


def _seed_users(db: Session) -> Dict[str, User]:
    out: Dict[str, User] = {}
    for item in USERS:
        user = db.execute(select(User).where(User.username == item["username"])).scalar_one_or_none()
        if user is None:
            user = User(
                username=item["username"],
                password_hash=hash_password(item["password"]),
                display_name=item["display_name"],
                role=item["role"],
                team=item["team"],
                email=item["email"],
            )
            db.add(user)
            db.flush()
        out[user.username] = user
    return out


def _seed_duty(db: Session, users: Dict[str, User]) -> None:
    today = date.today()
    for offset in range(0, 3):
        d = today + timedelta(days=offset)
        for team, username in DUTY_TEAMS.items():
            exists = db.execute(
                select(DutyRoster).where(
                    DutyRoster.duty_date == d, DutyRoster.team == team, DutyRoster.shift == "day"
                )
            ).scalar_one_or_none()
            if exists:
                continue
            db.add(
                DutyRoster(
                    duty_date=d,
                    team=team,
                    shift="day",
                    user_id=users[username].id,
                    status="on_duty",
                    note="自动生成的值班表",
                )
            )


def _seed_routing(db: Session) -> None:
    if db.scalar(select(func.count(RoleRouting.id))):
        return
    for rule in DEFAULT_ROLE_ROUTING:
        db.add(RoleRouting(**rule))


def _seed_ontology(db: Session) -> Dict[str, OntologyEntity]:
    for t in list(ENTITY_TYPES) + list(RELATION_TYPES):
        if not db.execute(select(OntologyType).where(OntologyType.code == t.code)).scalar_one_or_none():
            db.add(OntologyType(code=t.code, name=t.name, kind=t.kind, description=t.description))

    entities: Dict[str, OntologyEntity] = {}
    for type_code, items in STATIC_ENTITIES.items():
        for code, name, props in items:
            ent = db.execute(
                select(OntologyEntity).where(
                    OntologyEntity.type_code == type_code, OntologyEntity.code == code
                )
            ).scalar_one_or_none()
            if ent is None:
                ent = OntologyEntity(
                    type_code=type_code, code=code, name=name, props=props, source="static"
                )
                db.add(ent)
                db.flush()
            entities[code] = ent

    existing = {
        (r.relation_code, r.from_entity_id, r.to_entity_id)
        for r in db.execute(select(OntologyRelation)).scalars().all()
    }
    triples = [(c, f, t, w) for (c, f, t, w) in STATIC_RELATIONS]
    triples += [("APPEARS_IN", f, t, w) for (f, t, w) in EXTRA_APPEARS_IN]
    for rel_code, from_code, to_code, weight in triples:
        f, t = entities.get(from_code), entities.get(to_code)
        if not f or not t:
            continue
        key = (rel_code, f.id, t.id)
        if key in existing:
            continue
        db.add(
            OntologyRelation(
                relation_code=rel_code,
                from_entity_id=f.id,
                to_entity_id=t.id,
                weight=weight,
                source="static",
                props={"note": "种子关系"},
            )
        )
        existing.add(key)
    return entities


def _seed_skills(db: Session, admin: User) -> None:
    for item in SKILLS:
        skill = db.execute(select(Skill).where(Skill.slug == item["slug"])).scalar_one_or_none()
        if skill is None:
            skill = Skill(
                slug=item["slug"],
                name=item["name"],
                description=item["description"],
                stage=item["stage"],
                body_md=item["body"],
                version=1,
                status="published",
                published_at=datetime.now(),
                updated_by=admin.id,
            )
            db.add(skill)
            db.flush()
            db.add(
                SkillVersion(
                    skill_id=skill.id,
                    version=1,
                    body_md=item["body"],
                    description=item["description"],
                    changelog=item["changelog"],
                    created_by=admin.id,
                )
            )


def _chunk_text(text: str, size: int = 500, overlap: int = 50) -> List[str]:
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    chunks: List[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = end - overlap
    return chunks


def _seed_knowledge(db: Session) -> None:
    if db.scalar(select(func.count(KnowledgeDoc.id))):
        return
    docs: List[dict] = []
    for d in BUSINESS_DOCS:
        docs.append({**d, "doc_type": "business_doc"})
    for c in HISTORY_CASES:
        docs.append({**c, "doc_type": "history_case"})
    for i, d in enumerate(docs):
        doc = KnowledgeDoc(
            title=d["title"],
            doc_type=d.get("doc_type", "business_doc"),
            business_line=d.get("business_line", ""),
            problem_type=d.get("problem_type", ""),
            content=d["content"],
            tags=["种子知识", d.get("business_line", "")],
            quality=1.0 if d.get("doc_type") == "business_doc" else 0.9,
        )
        db.add(doc)
        db.flush()
        for idx, chunk in enumerate(_chunk_text(d["content"])):
            db.add(
                KnowledgeChunk(
                    doc_id=doc.id,
                    chunk_index=idx,
                    text=chunk,
                    token_len=len(chunk),
                    vector_id=f"doc{doc.id}_c{idx}",
                    meta={"title": doc.title, "doc_type": doc.doc_type,
                          "business_line": doc.business_line, "problem_type": doc.problem_type},
                )
            )
        if i < 3:
            db.add(
                OntologyAudit(
                    actor_id=None,
                    actor_name="system",
                    action="create",
                    target_kind="knowledge",
                    target_id=doc.id,
                    summary=f"种子知识入库：{doc.title}",
                    before={},
                    after={"title": doc.title, "doc_type": doc.doc_type},
                )
            )


def _seed_tickets(db: Session, users: Dict[str, User]) -> List[Ticket]:
    random.seed(20261120)
    created: List[Ticket] = []
    per_day: Dict[str, int] = {}
    now = datetime.now()

    for idx, item in enumerate(TICKET_SEEDS):
        day = (now - timedelta(days=item["days"]))
        key = day.strftime("%Y%m%d")
        per_day[key] = per_day.get(key, 0) + 1
        ticket_no = f"WO{key}{per_day[key]:04d}"
        assignee = None
        assignee_role = ""
        if item["status"] in ("processing", "resolved", "closed"):
            role = "customer_service"
            for rule in DEFAULT_ROLE_ROUTING:
                if rule["problem_type"] == item["pt"] and rule["business_line"] in (item["bl"], "*"):
                    role = rule["target_role"]
                    break
            assignee_role = role
            assignee = next((u.id for u in users.values() if u.role == role), None)

        created_at = (now - timedelta(days=item["days"])).replace(
            hour=9 + (idx % 8), minute=(idx * 7) % 60, second=0, microsecond=0
        )
        ai_done = item["status"] != "pending" or item["conf"] > 0
        ticket = Ticket(
            ticket_no=ticket_no,
            title=item["title"],
            content=item["content"],
            source=item["source"],
            reporter_name="演示用户",
            reporter_contact="138****0000",
            device_model=item["device"],
            app_version=item["version"],
            business_line=item["bl"] if item["adopted"] else "",
            problem_type=item["pt"] if item["adopted"] else "",
            status=item["status"],
            priority=item["priority"],
            team="客服中心",
            assignee_id=assignee,
            assignee_role=assignee_role,
            resolution_note=item.get("resolution", ""),
            closed_at=created_at + timedelta(hours=6) if item["status"] == "closed" else None,
            version=2 if item["adopted"] else 1,
            created_by=users["cs01"].id,
            created_at=created_at,
            updated_at=created_at + timedelta(minutes=20),
            ai_status="done" if ai_done else "queued",
            ai_trace_id=f"seed-trace-{idx:03d}",
            ai_business_line=item["bl"],
            ai_problem_type=item["pt"],
            ai_confidence=item["conf"],
            ai_need_human=item["human"],
            ai_summary=item["summary"],
            ai_solution=[{"step": i + 1, "action": s} for i, s in enumerate(item["solution"])],
            ai_evidence=[
                {"source": "doc", "title": BUSINESS_DOCS[idx % len(BUSINESS_DOCS)]["title"],
                 "score": round(0.8 - idx * 0.01, 3), "weight": 0.2},
                {"source": "user", "title": "用户补充信息", "score": 0.62, "weight": 0.5},
                {"source": "history", "title": HISTORY_CASES[idx % len(HISTORY_CASES)]["title"],
                 "score": round(0.7 - idx * 0.01, 3), "weight": 0.3},
            ],
            ai_talk_track=item["talk"],
            ai_verdict="resolved" if item["status"] == "closed" else "",
            ai_model="seed-demo",
            ai_chain="recommend",
            ai_updated_at=created_at + timedelta(minutes=1),
            ai_adopted=item["adopted"],
            ai_adopted_by=users["cs01"].id if item["adopted"] else None,
            ai_adopted_at=created_at + timedelta(minutes=15) if item["adopted"] else None,
        )
        db.add(ticket)
        db.flush()
        created.append(ticket)

        db.add(
            OperationLog(
                ticket_id=ticket.id, ticket_no=ticket.ticket_no, actor_id=users["cs01"].id,
                actor_name=users["cs01"].display_name, action="create",
                detail="客服建单", meta={"source": ticket.source}, created_at=created_at,
            )
        )
        if item["adopted"]:
            db.add(
                OperationLog(
                    ticket_id=ticket.id, ticket_no=ticket.ticket_no, actor_id=users["cs01"].id,
                    actor_name=users["cs01"].display_name, action="adopt",
                    detail="采纳 AI 建议并自动派单",
                    meta={"solution": item["solution"], "target_role": assignee_role},
                    created_at=created_at + timedelta(minutes=15),
                )
            )
            db.add(
                AIFeedback(
                    ticket_id=ticket.id, ticket_no=ticket.ticket_no, decision="adopt",
                    reason="AI 分类与方案可用",
                    chosen={"business_line": item["bl"], "problem_type": item["pt"],
                            "solution": item["solution"]},
                    rejected={}, actor_id=users["cs01"].id,
                    created_at=created_at + timedelta(minutes=15),
                )
            )
        elif item["conf"] > 0:
            db.add(
                AIFeedback(
                    ticket_id=ticket.id, ticket_no=ticket.ticket_no, decision="reject",
                    reason="涉及资金/账号安全，按规范转人工",
                    chosen={"action": "manual_review"},
                    rejected={"ai_problem_type": item["pt"]},
                    actor_id=users["cs01"].id,
                    created_at=created_at + timedelta(minutes=30),
                )
            )
        if item["status"] == "closed":
            db.add(
                OperationLog(
                    ticket_id=ticket.id, ticket_no=ticket.ticket_no, actor_id=users["cs01"].id,
                    actor_name=users["cs01"].display_name, action="close",
                    detail=item.get("resolution", "关单"),
                    created_at=created_at + timedelta(hours=6),
                )
            )
        # 事件审计（已投递）
        db.add(
            TicketEvent(
                event_id=f"seed-event-{idx:03d}",
                event_type="ticket.created" if not item["adopted"] else "ticket.updated",
                ticket_id=ticket.id, ticket_no=ticket.ticket_no,
                payload={"ticket_no": ticket.ticket_no, "event_type": "ticket.created"},
                idempotency_key=f"{ticket.ticket_no}:ticket.created:v1",
                status="sent", attempts=1, created_at=created_at,
                sent_at=created_at + timedelta(seconds=2),
            )
        )
        db.add(
            ProcessedEvent(
                idempotency_key=f"{ticket.ticket_no}:ticket.created:v1",
                stage="entry", ticket_no=ticket.ticket_no, created_at=created_at,
            )
        )

    _seed_agent_runs(db, created)
    return created


AGENT_CHAIN = ["classify", "extract", "recommend", "talktrack"]
AGENT_LATENCY = {
    "classify": (700, 1400),
    "extract": (600, 1200),
    "recommend": (2500, 5200),
    "talktrack": (900, 1800),
    "deposit": (1200, 2400),
}


def _seed_agent_runs(db: Session, tickets: List[Ticket]) -> None:
    random.seed(7)
    for idx, t in enumerate(tickets):
        if t.ai_status != "done":
            continue
        chain = AGENT_CHAIN + (["deposit"] if t.status == "closed" else [])
        created = t.created_at + timedelta(minutes=1)
        run = AgentRun(
            trace_id=t.ai_trace_id, ticket_id=t.id, ticket_no=t.ticket_no,
            event_type="ticket.created", chain="recommend", status="success",
            current_agent="writeback", steps_count=len(chain),
            latency_ms=sum(random.randint(*AGENT_LATENCY[a]) for a in chain),
            tokens=random.randint(1200, 3600), created_at=created,
            finished_at=created + timedelta(seconds=12),
        )
        db.add(run)
        db.flush()
        for agent in chain:
            lo, hi = AGENT_LATENCY[agent]
            db.add(
                AgentStep(
                    run_id=run.id, agent=agent, status="success",
                    input_summary=f"{t.ticket_no} {t.title[:20]}",
                    output={"summary": t.ai_summary, "confidence": t.ai_confidence},
                    model="deepseek-v4.1-flash", tokens=random.randint(200, 900),
                    latency_ms=random.randint(lo, hi), created_at=created,
                )
            )
    for agent, (lo, hi) in AGENT_LATENCY.items():
        total = random.randint(40, 90)
        db.add(
            AgentMetricSnapshot(
                bucket="1d", agent=agent, total=total, success=total - random.randint(0, 3),
                failed=random.randint(0, 3), avg_latency_ms=(lo + hi) // 2,
                p95_latency_ms=hi, tokens=total * 400,
            )
        )


def ensure_seed(force: bool = False) -> dict:
    """幂等灌入种子数据。返回统计，便于 /api/health 显示。"""
    stats: Dict[str, int] = {}
    with session_scope() as db:
        if _already_seeded(db) and not force:
            stats["skipped"] = 1
            return stats
        users = _seed_users(db)
        _seed_duty(db, users)
        _seed_routing(db)
        _seed_ontology(db)
        _seed_skills(db, users["admin"])
        _seed_knowledge(db)
        _seed_tickets(db, users)
        seed_row = db.execute(
            select(SystemSetting).where(SystemSetting.key == "seed_version")
        ).scalar_one_or_none()
        if seed_row is None:
            db.add(SystemSetting(key="seed_version", value=SEED_VERSION))
        else:
            seed_row.value = SEED_VERSION
        if not db.execute(
            select(SystemSetting).where(SystemSetting.key == "ai_policy")
        ).scalar_one_or_none():
            db.add(
                SystemSetting(
                    key="ai_policy",
                    value={
                        "auto_route_on_adopt": True,
                        "needs_human_when_low_confidence": True,
                        "blocked_auto_lines": ["payment_issue"],
                        "rag_weights": {"business_doc": 0.2, "user_supplement": 0.5, "history_case": 0.3},
                    },
                )
            )
        db.flush()
        stats = {
            "users": len(users),
            "routing_rules": len(DEFAULT_ROLE_ROUTING),
            "entities": db.scalar(select(func.count(OntologyEntity.id))) or 0,
            "relations": db.scalar(select(func.count(OntologyRelation.id))) or 0,
            "skills": len(SKILLS),
            "docs": db.scalar(select(func.count(KnowledgeDoc.id))) or 0,
            "tickets": len(TICKET_SEEDS),
        }
    log.info("种子数据完成：%s", stats)
    return stats
