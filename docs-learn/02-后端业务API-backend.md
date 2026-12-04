# 02 后端业务 API：`backend/app/` 全量走读

## 0. 这一册要解决的问题

后端这一层，剥掉框架壳子只干三件事：**把工单写进库**、**把每一次变更变成一条可投递的事件**、**把 Agent 的结果写回工单的一张表**。三件事都不难，难的是它们之间的两个约束：

- 写库和发消息必须同生共死。先落库再发消息，中间进程死掉，事件永久丢失，AI 永远不分析这张工单；先发消息再落库，消息到了 Agent 那边却查不到工单，整条链报错。`backend/app/services/ticket_service.py:184-187` 给出的答案是：`emit()` 根本不发消息，它只往 `ticket_events` 插一行；真正的投递交给后台轮询（`backend/app/services/event_outbox.py:89-119`）。
- AI 字段只能由一个地方写。5 个 Agent 接力，如果每个都直接 `UPDATE ticket SET ai_*`，后写的覆盖先写的，客服看到的方案和分类互相打架。后端这边的表现是：所有 AI 字段的落库入口只有 `adopt_ai`（`backend/app/services/ticket_service.py:429-472`）和被 Agent 服务调用的写回路径，路由层不做任何 `ticket.ai_xxx = ...` 赋值。

读完这一册，你手里剩下的问题会是"这个字段到底谁能写""这条事件为什么没投出去"，而不是"这个接口在哪"。

## 1. 核心概念表

| 术语 | 一句话解释 | 代码位置 |
|---|---|---|
| 事务性 outbox | 业务变更和"待投递事件"在同一个事务里落库，投递是之后的事 | `backend/app/services/event_outbox.py:23-51` |
| 幂等键 | `工单号:事件类型:版本号`，同一条事件重复到达只处理一次 | `backend/app/services/event_outbox.py:38-40` |
| binlog.pos | 事件里记录的就是工单 `version`，下游拿它排序、去重、断点续跑 | `backend/app/services/event_outbox.py:38-40` |
| 消费组 | `(topic, group)` 一个组内多 worker 竞争，不同组各收一份 | `backend/app/services/bus.py:53-121` |
| 派单四级 fallback | 精确 → (线,\*) → (\*,类) → (\*,\*)，priority 越小越优先 | `backend/app/services/ticket_service.py:324-339` |
| 采纳 adopt | 客服确认 AI 结果可用，回填分类 + 自动派单 + 记反馈 | `backend/app/services/ticket_service.py:429-472` |
| 值班兜底 | 当日 `on_duty` 找不到就退到最近的日期，再过滤停用账号 | `backend/app/services/ticket_service.py:342-355` |
| 技能热更新 | 发布即 `registry.invalidate()`，下一单生效，无需重启 | `backend/app/api/routers/skills.py:254-288` |
| 本体图 | 39 实体 / 48 关系，写在 SQLite 镜像图，接口只做读写封装 | `backend/app/api/routers/ontology.py:24` |
| P95 | 排序后按 0.95 分位取整，`latency_ms<=0` 不参与统计 | `backend/app/api/routers/dashboard.py:32-37` |
| seed_version | 幂等键，`system_settings['seed_version']` 等于 `1.0.0` 就整段跳过 | `backend/app/db/seed.py:51`、`backend/app/db/seed.py:511-513` |

## 2. 代码走读

### 2.1 `main.py`：启动顺序不是随便排的

`backend/app/main.py:79-117` 的 lifespan 顺序是：`init_db()`（81）→ `ensure_seed()`（82-85）→ `get_bus()`（87）→ `bus.bind_loop(asyncio.get_running_loop())`（88）→ 内嵌模式 `get_runtime()/attach(bus)/await start()`（91-97）→ `await bus.start()`（99）→ `OutboxDispatcher(bus, get_session_factory())`（101）+ `start()`（102）→ 挂到 `app.state`（104-106）。

为什么是这个顺序：

1. **建表必须最先**。`ensure_seed` 往 12 张表插数据，表不存在直接崩，`init_db()` 只 create 不迁移，所以它排在第一位。
2. **`bind_loop` 必须在任何 `publish_threadsafe` 之前**。`MemoryBus.publish_threadsafe` 的注释写得很直白：没拿到 loop 就 `RuntimeError`（`backend/app/services/bus.py:123-129`）。HTTP 线程、dispatcher 线程都要往主循环塞消息，这个 loop 只在 lifespan 里拿得到。
3. **Agent 先起、bus 后 start**。内嵌模式下 Agent 运行时要先把自己的 handler 注册到 bus 上（`attach`），如果 `bus.start()` 先跑，第一批 worker 起来时 handler 表是空的，第一条事件就静默丢掉。这行顺序改了不会报错，只会"第一次分析永远不跑"。
4. **dispatcher 最后起**。它一起来就开始扫 `pending` 并投递；此时 bus 已经 `start`、worker 已经在等队列，投出去就有人接。反过来写，投递会 200 条堆在无消费者的队列里，看似成功、实际全在内存里等。
5. **关闭按反序**（113-116）：先 `dispatcher.stop()` 停止产生新投递，再停 Agent，最后 `bus.stop()` 取消 worker。反过来会让正在跑的分析被连根砍掉。

11 个模块的注册靠 `ROUTER_MODULES`（`backend/app/main.py:36-48`）加字符串动态导入（`backend/app/main.py:53-65`）。好处是新增模块只改一处；代价是 `ModuleNotFoundError` 在非 prod 环境只降级成 warning 并把缺失模块名塞进 `missing`（59-64），于是"某个模块 404 了但服务照常起来"，这份缺失清单由 `/api/health` 的 `missing_routers` 字段吐出来（`backend/app/api/routers/health.py:50`）。

前端静态托管有前置条件（`backend/app/main.py:143-144`）：`settings.serve_frontend` 为真、`frontend/dist` 目录存在、`os.path.isdir` 通过，三者都成立才 `app.mount("/", StaticFiles(html=True))`。所以只跑后端也能起，只是根路径 404。

### 2.2 `ticket_service.py`：全项目最重要的 571 行

**`create_ticket`（199-216）**：对 `ticket_no` 冲突重试 5 次（206），只对 `ticket_no` 冲突重试（`_is_ticket_no_conflict` 193-196 只认异常文本里有没有 `ticket_no`），其它异常立刻抛（210-211）。每次重试前 `db.rollback()`（213）并 `sleep(0.005*(attempt+1))`（215）。原因是 docstring 里写着的实测：20 并发压测有 3.27% 报 500，全是工单号撞车。退避不是礼仪，是让撞车的那个事务先提交完。

**`_create_ticket_once`（219-251）**：一次事务写三样东西——`Ticket`（237-238，`ai_status` 直接置 `queued`，235）、`OperationLog(action="create")`（239-249）、`TicketEvent`（`emit`，250，并且顺带再把 `ai_status` 置一次 `queued`）。三样必须同一条事务，否则出现"工单在、事件不在"的孤儿。

**`apply_update`（254-297）**：`version += 1` 有条件——只有映射字段真的变了才 `setattr` 并记进 `changed`（272-274），`changed` 为空直接 `return []`，既不 +1 也不写日志也不发事件（275-276）。这就是"点两次保存不会把版本顶到 3"的原因。`closed_at` 联动是硬编码：状态变 `closed` 且 `closed_at` 为空才写 `datetime.now()`（278-279）。

**`emit`（184-187）** 全项目最容易看错的函数：它不发消息。它调 `enqueue_event` 插一行 `ticket_events`，并把 `ai_status` 置 `queued`。所以"AI 没跑"的排查第一站永远是 `ticket_events` 表，不是日志。

**`match_routing` / `duty_user_for` / `auto_assign`（324-423）**：四级 fallback 是硬编码的四次比较（334-339），`pick` 内部用 `min(priority)`（330-332）。无规则时 `simulate_routing` 明确给 `dev` / `产研支撑组` / `needs_human=True`（360-368），`auto_assign` 则直接返回 `assigned: False`（390-391）——两种策略，一个给人看，一个给系统用。

**`adopt_ai`（429-472）**：先卡 `ai_status != "done"` 就返回 `{"ok": false}`（431-432），路由层拿这个 false 走 409 回滚（`backend/app/api/routers/tickets.py:130-132`）。通过后一次写四张表：`Ticket` 回填分类 + 采纳标记（436-440）、`auto_assign` 顺带写 `ticket.team/assignee_role/assignee_id` 和一条 assign 日志（387-415）、`OperationLog(action="adopt")`（444-454）、`AIFeedback(decision="adopt")`（455-470）。四张表一条事务，中途任何一步抛错全部回滚。

**`reject_ai`（475-509）**：不复用 `adopt_ai`，独立写 `ai_adopted=False`、`OperationLog(action="reject")`、`AIFeedback(decision="reject", rejected={...})`。`reanalyze`（512-528）值得单看：它**不走 `emit`**，自己 `enqueue_event`（526），所以它不需要 `before` 快照也能造事件。

### 2.3 `bus.py`：245 行的两种实现

`MemoryBus` 用 `(topic, group)` 当字典 key，每个 key 一个 `asyncio.Queue`（`backend/app/services/bus.py:72-77`），`start()` 为每个 key 起 `workers_per_topic` 个 `asyncio.Task`（84-91）。`publish` 遍历同 topic 的**所有**队列逐个 `put`（117-121）——这就是消费组语义：不同 group 各收一份，同 group 内多 worker 抢同一条。单条 handler 抛异常只 `failed += 1`，不拖垮整组（103-105）。

`KafkaBus`（145-275）的线程模型是"一个订阅一个 Consumer + 一个 daemon 线程"，`group.id` 拼成 `f"{group_prefix}.{group}"`（220-227），消费到消息用 `asyncio.run_coroutine_threadsafe(handler(payload), loop)` 回投主循环并同步等结果，超时是 `agent_timeout+30`（241-242）。docstring（148-152）记了三个曾经踩崩的接口对齐点，其中"`subscribe` 会先于 `start` 被调用"（208-214）最坑。

`build_bus()`（281-284）只判断一件事：`settings.kafka_bootstrap` 是否为空。空就 `MemoryBus(workers_per_topic=settings.agent_concurrency)`，非空就 Kafka。语义一致、实现不同，这是"本地单机也能跑全链路"的开关。

### 2.4 `event_outbox.py`：至少一次，不是恰好一次

`OutboxDispatcher` 0.4 秒一轮（57-61），每轮开**新** Session（92）取最多 50 条 `pending`（95-104），逐条 `publish_threadsafe`（107），成功置 `sent`（108-109），失败 `attempts += 1`、`last_error` 截 1000 字（112-113），第 5 次转 `failed`（114）。

为什么是"至少一次"：`publish` 成功之后、`commit` 之前进程被杀，下一轮还会把同一条 `pending` 再投一次（因为状态没落库）。反过来也成立——投递成功但标记失败，重投。要做到"恰好一次"，靠的是下游的幂等键（`工单号:类型:版本号`）加 `processed_events` 唯一约束，不是靠这里。`binlog.pos` 存的就是 `ticket.version`，`version` 每次真实变更 +1，所以下游天然能判断"这条我处理过没有、比上次新还是旧"。

### 2.5 `core/deps.py` 与 `core/agent_bridge.py`

鉴权在 `deps.py:17-29`：`HTTPBearer(auto_error=False)` 拿 token → `decode_token` → `db.get(User, int(payload["sub"]))` → 不存在或 `is_active=False` 一律 401。**角色权限在依赖层校验，不在路由体里**：`require_roles` 是个工厂（32-40），`admin_only`（47）和 `ops_admin`（49）是两个现成实例，路由函数参数写 `user: User = Depends(ops_admin)` 就完成了 403 拦截。少数路由为了给出更细的中文提示，会在函数体里再 `in_roles` 判一次（`backend/app/api/routers/tickets.py:73-74`、`126-127`）。

`agent_bridge.py` 解决"Agent 和后端分开部署"的问题：内嵌模式直接 `from agent_service.app.runtime import get_runtime` 拿状态（29-31），分离模式用 `httpx` 打 `/api/agent/status`（36-41），3 秒超时，失败返回 `available: False` 而不是抛异常（42-43）。所以大屏在 Agent 挂掉时照常渲染，只是顶部亮红灯。

### 2.6 四个最难的 router

**`tickets.py`（276 行）**：`adopt`（119-135）先查角色，再调 service，`ok: false` 就 `db.rollback()` 抛 409——这个 409 是契约的一部分，前端据此弹"AI 还没出结果"。`reanalyze`（152-161）只 commit 不 refresh，因为它返回的是事件而不是工单。`timeline`（164-217）三表联合：`TicketEvent`（171-173）、`OperationLog`（174-176）、`AgentRun`（177-179），并且把 outbox 的 `attempts`、`sent_at` 原样吐出来（187-189）——排障时"事件插了但投了 4 次还没成功"一眼可见。`{no}/ai`（220-276）再往下钻一层：最近 5 个 run（227-229）+ 每个 run 的 steps（232-234）+ 全部 feedback（259-261）。

**`dashboard.py`（271 行）**：`overview`（40-156）做 6 组分组统计（工单状态、AI 状态、run 状态、run 链路、近 N 天趋势、AI 明细），P95 在 32-37，采纳率是 `adopted / ai_done`（136，注意分母是"AI 已完成"而不是"全部工单"），趋势补零在 107-116，人效折算在 85-89（`ai_adopted` 每单 12 分钟、`ai_status=done` 未采纳每单 6 分钟）。`agents`（159-216）先按 agent 分组聚合，再把 `latency_ms<=0` 的行单独排除出均值（165 的注释说明：不排除会把均值拉成 0）。

**`ontology.py`（391 行，最大）**：全部读写都走 `store`（24 行 `get_graph_store()`），路由只做参数校验和审计：新增实体先校验 `type_code` 白名单（155-156）、`normalize_code` 归一（157）、查重（158-164）、`store.upsert_entity`（165）、`store.audit`（166-175）。删除实体时内置本体是禁区（221-222），并且先级联删关系再删实体（224-231）。`insights`（359-380）给的是治理价值：跨业务线反复出现的问题（362）+ 高频问题实体 top10（363-368）+ 自动发现数量（369-371）。

**`skills.py`（378 行）**：版本与热更新是核心。`publish`（254-288）把 `version+1`、写一条 `SkillVersion`（266-275）、写日志、`registry.invalidate()`（287），返回里带 `hot_reloaded: true`（288）。`rollback`（291-335）不是把版本号退回去，而是"取旧正文 → 生成新版本"（306-322），历史永远只增不减。`update`（219-251）改正文会把状态打回 `draft`（237）——编辑不等于发布，这一步是刻意的。

### 2.7 其余七个 router

| 文件 | 路径前缀 | 职责 | 值得注意的接口 |
|---|---|---|---|
| `auth.py` | `/api/auth` | 登录 / 当前用户 / 改密码 | `login`（24-34）先验密码 401、再验 `is_active` 403，顺序不能换 |
| `users.py` | `/api/users` | 用户管理，写操作仅 admin | `reset-password`（100-118）只改 hash 并记日志，不踢在线会话 |
| `duty.py` | `/api/duty` | 值班表：决定采纳后派给谁 | `oncall`（103-124）不传 team 就先 `match_routing` 反查团队，没有规则直接 404 |
| `routing.py` | `/api/routing` | 派单规则 CRUD + 干跑 | `simulate`（106-112）不落库，把 `input` 和两个 label 一起返回，方便对照 |
| `knowledge.py` | `/api/knowledge` | 知识库：切块 + 向量化 + 检索 | `search`（206-257）向量库异常时退回 `like` 关键词并标 `mode: keyword_fallback`（218-239） |
| `ai.py` | `/api/ai` | 运行记录 / 步骤 / 指标 / 队列 / 反馈 | `create_feedback`（106-140）`decision=adopt` 时直接调 `adopt_ai`，判 false 就 409（118-122） |
| `health.py` | `/api` | 健康检查与全局枚举 | `/meta`（54-92）是前端所有下拉框的数据源，字段名以它为准 |

### 2.8 `db/seed.py`：946 行种子与它的幂等键

幂等键是 `system_settings['seed_version']`，值 `1.0.0`（`seed.py:51`、`511-513`），`ensure_seed` 命中且非 `force` 就整段跳过（904-906）。力度的分层很细：用户按 username 查重（519-530）、值班按 `(日期,团队,班次)` 查重（540-546）、路由和知识库只要表里有数据就整段跳过（560-561、659-660）、本体按 `(类型,code)` 和 `(关系,起,止)` 三元组查重（574-585、587-610）。

覆盖量（`seed.py:53-508`）：6 用户、13 个团队 × 3 天 = 39 条值班、10 条派单规则、`STATIC_ENTITIES` 加 10 条额外 `APPEARS_IN`（80-91）、5 个技能、13 篇知识（8 业务文档 + 5 历史案例）、12 张工单，每张工单再生成 1 条 `TicketEvent(status="sent")`、1 条 `ProcessedEvent`、若干 `OperationLog` 和 `AIFeedback`（829-845），最后由 `_seed_agent_runs`（861-897）补 run/step/`AgentMetricSnapshot`。`random.seed(20261120)`（706）和 `random.seed(7)`（862）把随机数钉死，任何人跑出来的演示数据一致。

缺了会怎样：少了 `DUTY_TEAMS` 的团队，`auto_assign` 只填角色不填人（`ticket_service.py:395-396` 的 `if user`），列表页"处理人"整列空白；少了 `EXTRA_APPEARS_IN`，跨业务线洞察只剩单跳，`insights` 的 `cross_line_problems` 空；少 `AgentMetricSnapshot`，大屏 P95 与平均耗时全 0；少工单的 `ai_status=done`，采纳率分母为 0，`overview` 直接返回 `adopt_rate: 0.0`。

### 2.9 `schemas/`：边界只做形状，不做业务

`TicketCreate`（`backend/app/schemas/tickets.py:9-20`）真正必填的只有两个：`title`（2–255 字）和 `content`（≥2 字），其余全有默认值（`source="app"`、`priority="normal"`、其余空串）。`TicketPatch`（23-33）全是 `Optional`，配合路由的 `model_dump(exclude_unset=True)`（`backend/app/api/routers/tickets.py:98`）才能区分"没传"和"传了空"。业务规则一概不在这层：状态合法性、AI 是否完成、角色能不能建单，全部在 service 与 deps 里。这层的价值是让 400 在进业务之前发生，日志里不出现半截事务。

## 3. 一条真实调用链

`POST /api/tickets` 建单，走完后端这一半：

1. `tickets.py:67-78` 收 `TicketCreate`，`if user.role not in ("admin","customer_service","content_ops")` 抛 403（73-74）。
2. `create_ticket` 外层循环（`ticket_service.py:206`），`_create_ticket_once` 取号（221，持久计数器 `ticket_seq:WO<yyyymmdd>`）。
3. 同一事务里写 `Ticket`（`ai_status="queued"`，235）、`OperationLog`（239-249）、`TicketEvent(status="pending")`（`event_outbox.py:41-50`，`binlog_pos = ticket.version = 1`）。
4. 路由 `db.commit(); db.refresh(ticket)`（`tickets.py:76-77`），返回 `ticket_detail`，HTTP 200，此时 AI 一行没跑。
5. 最多 0.4 秒后 `OutboxDispatcher.dispatch_once` 扫到这条 pending（`event_outbox.py:95-104`），`publish_threadsafe("hm.ticket.events", payload)`（107），标记 `sent`（108-109）+ `commit`（116）。
6. Agent 侧消费、分析、写回，`ai_status` 从 `queued → processing → done`。
7. 客服点采纳：`POST /api/tickets/{no}/adopt`（`tickets.py:119-135`）→ `adopt_ai`（`ticket_service.py:429-472`）四表一事务 → commit → 返回 `ticket_detail` + `routing`。

第 4 步返回的耗时是几十毫秒级，第 6 步是分钟级，中间靠的就是那条 0.4 秒轮询的事件行。

## 4. 设计决策与反事实

| 决策 | 代码位置 | 不这么做会怎样（可观察故障） |
|---|---|---|
| `emit` 只插表不发消息 | `ticket_service.py:184-187` | 进程在 commit 后、publish 前被杀，工单永远停在 `ai_status=queued`，`ticket_events` 里连行都没有，无法重投 |
| dispatcher 独立 Session | `event_outbox.py:92` | 复用请求 Session，长轮询会把连接池占满，10 个并发建单后接口全挂 |
| 工单号冲突只重试 5 次 | `ticket_service.py:206` | 无限重试在持续撞车时把请求线程钉死；不重试则 20 并发下 3.27% 直接 500 |
| 无变化不 +1 版本 | `ticket_service.py:275-277` | 前端连点保存把 version 顶到 5，幂等键跟着变，AI 对同一份内容重复分析 5 次 |
| 路由只 commit，逻辑在 service | `tickets.py:90-103` | 逻辑写进路由后，Agent 侧调 `adopt_ai` 走不到同一套校验，出现两条不同的采纳语义 |
| adopt 校验 `ai_status=="done"` | `ticket_service.py:431-432` | 允许采纳半成品，`ai_solution` 为空时 `auto_assign` 的 summary 退化成空串，派单理由空白 |
| 技能发布才 invalidate | `skills.py:287` | 每次编辑就刷新，草稿正文会被下一单直接吃进 prompt，线上话术主任意改动即生效 |
| 种子用固定随机种子 | `seed.py:706`、`862` | 每次重建库大屏数字都不同，截图与文档对不上，无法复核 |

## 5. 坑与陷阱

**坑 1：`Ticket.status` 服务端没有流转白名单。** `TicketPatch.status` 只是 `Optional[str]`（`schemas/tickets.py:24`），`apply_update` 的映射表直接 `setattr`（`ticket_service.py:257-267`），唯一的硬编码联动是 `closed` 时补 `closed_at`（278-279）。写一个 `status="foo"` 会成功落库，大屏 `by_status` 只遍历 `STATUS_LABELS` 那 5 个 key（`dashboard.py:124-127`），于是这张工单在所有状态统计里消失，总数却还算着它。这里没有"完整状态机"，别按有状态机去理解。

**坑 2：AI 字段在 `ai` 子对象里，不是平铺。** `ticket_detail` 返回的是 `ticket_brief` 打底 + `"ai": ai_card(ticket)`（`ticket_service.py:149`、`166`）。前端按 `data.ai_summary` 读会拿到 `undefined`，正确路径是 `data.ai.summary` / `data.ai.solution` / `data.ai.verdict`。`ai_confidence` 例外——它在 `ticket_brief` 顶层也有一份（102 行附近），所以"有的字段平铺、有的在子对象"这个混合契约最容易读错。

**坑 3：`closed_at` 那段条件有一半是死代码。** `ticket_service.py:280-281` 写的是 `if ticket.status in ("processing","resolved") and ticket.status != "closed"`，后半句恒真。现象无害、读代码时容易误以为存在状态互斥校验。

**坑 4：`duty.py` 的分页总数是假的。** `paginate([...], len(rows), ...)`（`duty.py:90`），`total` 恒等于"本页条数"，翻页时前端永远只知道当前页有几条。

**坑 5：`ontology.py` 的关系列表先分页后过滤。** `code` 过滤发生在 `paginate` 之后（`ontology.py:257-264`），`total` 是全表数、`items` 是过滤后的子集，页面上出现"共 48 条，本页 2 条"。

**坑 6：`datetime.utcnow()` 混进本地时间体系。** `dashboard.py:92` 和 `ai.py:178` 用 `utcnow()` 算近 N 天窗口，而所有 `created_at` 是 `datetime.now()` 的 naive 本地时间（`common/models.py` 默认值），窗口起点整体偏移 8 小时；`skills.py:189`、`264`、`311` 用 `utcnow()` 写 `published_at`，管理页显示的时间比实际早 8 小时。

**坑 7：`reanalyze` 和 `emit` 是两套登账逻辑。** `reanalyze`（`ticket_service.py:512-528`）自己调 `enqueue_event`、自己 `version += 1`，没有走 `emit`。以后给 `emit` 加字段（比如统一补 `trace_id`），这里会被漏掉。

**防复发**：新增任何写工单字段的入口，先在 `apply_update` 的映射表里确认它是否该参与 `version += 1`；新增事件一律走 `emit`；新增 AI 字段一律进 `ai_card`，不要平铺。

## 6. 与其他册的关系

- **01 契约层（`common/`）**：本册所有表名、事件名、枚举都来自 `common/models.py` 与 `common/events.py`，那些文件的字段名是这四个部分的共同真相。读这册前先确认 `ai_need_human`（表列）和 `ai_needs_human`（AI 产出 JSON 键）不是同一个东西。
- **03 Agent 运行时（`agent_service/`）**：本册在第 5 步把事件交出去，接盘的是 03 册的 `runtime.py`。`binlog.pos` 与幂等键的格式在两册里必须一致。
- **04 前端（`frontend/`）**：第 5 节坑 2 就是 02 与 04 之间的契约裂缝；前端所有下拉框应当只从 `/api/meta`（`health.py:54-92`）取，不要自己维护一份中文映射。

## 7. 自测 10 问

1. lifespan 里 `bus.bind_loop` 为什么必须早于 `OutboxDispatcher.start()`？晚一行会发生什么？
2. `emit()` 到底做了什么、没做什么？"AI 不分析"的排查第一站是哪张表？
3. `apply_update` 在什么条件下不 +1 版本？这个设计防住了哪种前端行为？
4. `adopt_ai` 一次事务写了哪四张表？中途抛错时哪张表会留下脏数据？
5. `MemoryBus` 的 `(topic, group)` 为什么不能只用 `topic` 当 key？
6. outbox 为什么是"至少一次"？"恰好一次"靠什么补上？
7. `binlog.pos` 存的是什么？下游拿它判断什么？
8. `match_routing` 的四级 fallback 顺序是什么？全都落空时 `auto_assign` 与 `simulate_routing` 的行为差在哪？
9. `GET /api/tickets/{no}` 里 AI 字段的访问路径是什么？哪个字段是例外？
10. `seed_version` 命中后哪些步骤还会执行、哪些整段跳过？





