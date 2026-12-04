# 01-数据契约层-common

> 讲 `common/` 九个文件：表模型、事件、工单号、AI 产出契约、本体、LLM 网关、配置、连接、鉴权。

## 0. 这一册解决什么问题

`common/` 不实现业务，只规定"东西长什么样"。但它定死了三件重事。

**谁说了算**。工单被采纳后 `tickets.business_line` 是事实，`tickets.ai_business_line` 只是 AI 的猜测。两个字段同表、几乎同名、地位完全不同。分不清，统计口径就会把猜测当事实。

**同一条消息会不会被处理两次**。整套系统靠幂等键一根绳子拴住重复投递。键的格式在 `common/events.py:143`，第三段来自 `tickets.version`；而这个字段同时还是乐观并发版本号。一个字段兼两份工，是本册的主线。

**AI 挂了还能不能跑**。`common/llm.py` 是唯一模型出口，失败策略是"熔断 + 返回 None"，不是抛异常。上层拿到 None 就降级成规则算法。

打个比方：`common/` 是这套系统的会计制度。它不生产货物（业务在 backend），不跑运输（Agent 在 agent_service），但它规定凭证怎么编号、账簿怎么记、哪些数字能进报表。制度错了，后面每张报表都错。

## 1. 核心概念表

| 术语 | 一句话 | 位置 |
|---|---|---|
| 事实源 | 业务真相只一份，其余是投影或账本 | `common/models.py` 全文 |
| outbox | 改工单与写事件同事务落库，提交后再投递 | `common/models.py:160-179` |
| 事件幂等键 | `工单号:事件类型:版本号` | `common/events.py:143` |
| 阶段幂等键 | `stage:消息键:stage`，落 `processed_events` 单列唯一 | `agent_service/app/idempotency.py:68` |
| 水位 | 当日已用最大序号，给新号兜底 | `common/ids.py:28-58` |
| 乐观版本号 | `version` 每次有效变更 +1，兼幂等键第三段 | `common/models.py:126` |
| JSON 列 | 值须可序列化，写入前要归形状 | `common/models.py:127,141,142` |
| 本体 | 6 类实体 + 5 类关系的静态清单 | `common/ontology.py:33-48` |
| 静态投影 | 不查库，直接扫内存元组算关系 | `backend/app/services/ticket_service.py:67-74` |
| 熔断 | 失败后 N 秒内直接判不可用，不再打网关 | `common/llm.py:104-107` |
| 降级 | 模型不可用时上层换规则，`mode` 标 heuristic | `common/llm.py:141-142` |
| `hash_embedding` | n-gram 哈希成 512 维，离线、跨进程一致 | `common/llm.py:249-257` |
| 置信度钳制 | 压进 `[0,1]`，只管会进工单表的那两个 | `common/ai_contract.py:47-50,97-100` |
| `AGENTS` | Agent 名字唯一清单，大屏与轨迹都读 | `common/ai_contract.py:13-22` |
| WAL | SQLite 预写日志，多进程可并发读 | `common/db.py:37` |
| `override=False` | 环境变量 > `.env`，降级测试靠它生效 | `common/config.py:21` |
| JWT | HS256，`sub` 存 user id | `common/security.py:26-35` |

## 2. 代码走读

### 2.1 `ids.py`：工单号为什么不能"按当日计数"

号是 `WO + yyyymmdd + 4 位日序`，拼在 `common/ids.py:113`。序号存 `SystemSetting`，键 `ticket_seq:WO<yyyymmdd>`（`common/ids.py:82`）。

最直觉的写法是 `COUNT(*) WHERE ticket_no LIKE 'WO20261127%'` 加一。`common/ids.py:30-34` 的注释把这条路堵死了：**删单后重号，旧幂等键会把新工单的 `ticket.created` 判成重复事件丢掉，AI 永远不分析。**

拆开看：昨天建了 `WO202611270001`，分析完，`processed_events` 里留下 `orchestrator:event:WO202611270001:ticket.created:1`。今天这单被删。按计数取号，下一单又叫 `WO202611270001`，幂等键与历史一模一样，落库撞唯一约束，`acquire()` 返 False，`runtime.py:261` 判定重复直接 return。工单安静躺在列表里，`ai_status` 永远是 `queued`，日志只有一句"重复事件丢弃"。

所以取号改成只增不退：`_bump_watermark_from_history`（`common/ids.py:28-58`）取两个来源的最大值——工单表当日最大号（`:42-47`）+ `processed_events` 幂等键解析出的最大号（`:49-57`）。后者专治"工单删了但幂等键还在"。回归测试 `tests/test_numbering.py:23-30`：造号 b、删单、再取号 c，断言 c 的序号大于 b。

并发是三层保险（注释在 `common/ids.py:74-77`）：

```python
# common/ids.py:84-112 节选
with _SEQ_LOCK:                                     # ① 进程内锁
    if _dialect_name(db) in _LOCKING_DIALECTS:
        stmt = stmt.with_for_update()               # ② MySQL/PG 行锁
    row = db.scalar(stmt)
    if row is None:
        with db.begin_nested():                     # ③ SAVEPOINT 兜首次建行
            db.add(SystemSetting(key=key, value={"n": seed}))
    stored = int((row.value or {}).get("n", 0))
    if locking:
        seq = stored + 1
    else:
        seq = max(stored, _SEQ_HIGH.get(key, 0)) + 1  # SQLite 叠加进程内水位
        _SEQ_HIGH[key] = seq
```

三层各管一段：进程锁（`common/ids.py:14`）管同进程多线程；行锁管多副本跨进程；SQLite 没有 `FOR UPDATE`（`_LOCKING_DIALECTS` 见 `common/ids.py:21`），补一份进程内字典 `_SEQ_HIGH`（`common/ids.py:19`）顶替"读到别人未提交的新值"。SAVEPOINT（`:96`）只包"首次插入计数器行"这一小段，撞主键只回滚这一小段——否则建单事务里已排好的 `OperationLog`、`TicketEvent` 会一起没。

现场数字在 `common/ids.py:74-76`：Locust 20 并发建单，3.27% 报 `Duplicate entry 'WO202611270117' for key 'tickets.ix_tickets_ticket_no'`。注意这与上面是两个不同的 bug：一个是并发写重号（500 看得见），一个是删单重号（静默丢事件，看不见）。后者更毒。

### 2.2 `events.py`：事件形状与分流

`Topics`（`common/events.py:25-36`）9 个主题各管一类消息：`hm.ticket.events` 是变更入口（outbox 只往这发）；`hm.agent.classify` / `.extract` / `.recommend` / `.talktrack` / `.deposit` 是五站信封（后两站二选一：关单走 deposit，没关单走 talktrack）；`hm.agent.result` 是全链产出汇总，只有写回订阅；`hm.agent.dlq` 是死信。

`WRITEBACK` 常量定义了（`:33`）但实际没用作主题——`graph.py:99-103` 的 `result_topic()` 直接返回图里 writeback 节点的 topic，找不到才回退 `Topics.RESULT`。真写回主题是 `hm.agent.result`。

事件本体 `TicketEvent`（`:74-86`）带 `before`/`after` 双快照，字段名与 `tickets` 表逐字对齐（`:39-61`），消费端零翻译。`BinlogMeta`（`:64-71`）是仿位点，`pos` 默认填 `after.version`（`:150`），不参与幂等，只为将来接 Canal 时字段不用改。

幂等键就一行（`common/events.py:143`）：

```python
idem = f"{after.ticket_no}:{event_type}:{after.version}"
```

三段分工：定位工单 / 区分建单改单关单 / 区分第几次变更。第三段必须是 `version` 而非时间戳——`version` 是单调整数（`ticket_service.py:277` 每次有效变更 +1），有全序；时间戳会因时钟、精度、同时写入而重复。

`event_type_for()`（`:154-159`）三条分支：`before is None` → `ticket.created`；`after.status == "closed"` 且 `before.status != "closed"` → `ticket.closed`；其余 `ticket.updated`。第二条是**双向条件**，已关单再改一次只会产生 `updated`，不会重复触发闭环链。

`routing_chain()`（`common/events.py:88-92`）按 `after.status == "closed"` 分 closure/recommend。但它**全仓一次都没被调用**（grep 只有定义处）。真分流在 `agent_service/app/runtime.py:273`：`chain = "closure" if ticket.status == "closed" else "recommend"`。两者数据源不同：前者读事件快照，后者读库里最新值。差别在积压：事件说已关单，消息躺了三十秒，期间客服改回处理中，按快照会走闭环链，按库走推荐链。代码选后者（闭环判定必须基于当前状态），`routing_chain()` 现在是契约占位，不是活代码。

### 2.3 `models.py`：事实、账本、日志

20 张表按角色分三类（`__all__` 在 `common/models.py:439-463`）。

**事实源**：`tickets:97`、`users:40`、`duty_roster:56`、`role_routing:73`、`knowledge_docs:216`、`skills:325`。

**账本/日志（只增不改）**：`ticket_events:160`（outbox 账本）、`processed_events:198`（幂等账本）、`operation_logs:182`、`ontology_audit:304`、`agent_runs:361`、`agent_steps:380`、`agent_metric_snapshots:413`、`ai_feedback:396`。

**可重建投影**：`knowledge_chunks:236`（`vector_id` 指 Milvus `:245`）、`ontology_types:252`/`entities:266`/`relations:286`（Neo4j 的来源）、`skill_versions:344`。外加配置表 `system_settings:430`，工单号计数器住这儿（`value` 是 JSON `:435`）。

分类决定运维动作：事实源要备份，账本要能按 id 追，投影可删了重建。注意账本里最不能丢的是 `processed_events`——一丢，历史事件会被重新消费一遍。这也是 `ids.py` 把幂等键当水位来源的原因。

**15 个 JSON 列**，写库前必须能序列化，否则 SQLite 直接报 `type 'dict' is not supported`：`tickets.extra_info:127`、`ai_solution:141`、`ai_evidence:142`、`ticket_events.payload:171`、`operation_logs.meta:192`、`knowledge_docs.tags:229`、`knowledge_chunks.meta:246`、`ontology_entities.props:277`、`ontology_relations.props:299`、`ontology_audit.before:314`/`after:315`、`agent_steps.output:388`、`ai_feedback.chosen:407`/`rejected:408`、`system_settings.value:435`。

反过来的都是字符列：`ai_summary:140`、`ai_talk_track:143` 是 Text，`ai_verdict:144` 是 `String(24)`，`ai_model`/`ai_chain`/`ai_trace_id` 是 String。写错类型不是"数据难看"，是整条回流事务回滚（`writeback.py:33-55` 的 `_text()` 就为这个存在，回归测试 `tests/test_writeback_shapes.py:15`）。

**13 个唯一约束**各挡一件事：`users.username:44`、`duty_roster(duty_date,team,shift):60`（同团队同班次两个人）、`role_routing(business_line,problem_type):78`（同组合两规则）、`tickets.ticket_no:105`（并发重号最后一道闸）、`ticket_events.event_id:167`、`ticket_events.idempotency_key:172`（同工单同事件同版本重复入队）、`processed_events.idempotency_key:204`、`ontology_types.code:258`、`ontology_entities(type_code,code):269`、`ontology_relations(relation_code,from,to):290`（幂等建边的基石）、`skills.slug:331`、`skill_versions(skill_id,version):346`、`system_settings.key:434`。

重点看 `processed_events`（`common/models.py:198-207`）：只有 `idempotency_key` 单列唯一，**没有** `(stage,key)` 联合唯一。这就是 `agent_service/app/idempotency.py:65-69` 那段注释的由来——落库时把 stage 编进键，否则同一工单的 classify 与 recommend 会互相顶掉。实际键形如 `orchestrator:event:WO…:ticket.created:1`（`runtime.py:261` 传 `event:{key}`、stage=orchestrator）与 `classify:WO…:ticket.created:1:classify`（`runtime.py:367` 先在键尾拼 stage，`idempotency.py:68` 再在键头拼一次）。stage 出现两次是两处代码各拼一遍，不是笔误。

**`version` 的双重身份**（`common/models.py:126`）。一是乐观版本号：`ticket_service.py:277`、`ticket_service.py:515` 各 +1，详情接口带出去（`ticket_service.py:162`）。二是事件幂等键第三段（`common/events.py:143`）。两份工同时成立的前提是"一次有效变更 = 一个版本 = 一个事件"。谁绕过 service 直接 `ticket.status = "closed"` 提交，version 不变而状态变了，幂等键撞上一条，事件被静默丢（`ticket_events.idempotency_key` 唯一 `:172`）。AGENTS.md 那条"状态必须走 service"铁律，根子在这条算术前提。

**20 个 `ai_*` 列**全在 `common/models.py:133-154`。状态 5 个：`ai_status:133`、`ai_run_id:134`、`ai_trace_id:135`、`ai_chain:146`、`ai_model:145`。结论 3 个：`ai_business_line:136`、`ai_problem_type:137`、`ai_confidence:138`（Float）。内容 4 个：`ai_summary:140` Text、`ai_solution:141` JSON、`ai_evidence:142` JSON、`ai_talk_track:143` Text。判定 2 个：`ai_need_human:139` Boolean、`ai_verdict:144` `String(24)`（`resolved/unresolved/unknown`）。计量 3 个：`ai_tokens:147`、`ai_latency_ms:148`、`ai_updated_at:149`。采纳 3 个：`ai_adopted:152`、`ai_adopted_by:153`、`ai_adopted_at:154`。

**`ai_need_human` vs `needs_human`**。列名没 s（`:139`），AI 产出键名有 s（`common/ai_contract.py:41`）。写回翻一次：`writeback.py:101-103` 读 `classification["needs_human"]` 写 `ticket.ai_need_human`；输出再翻回：`ticket_service.py:124` 的 `"needs_human": ticket.ai_need_human`。原因很简单：列名要守 `ai_` 前缀，JSON 键名要跟 prompt 一致。坑在过滤器参数叫 `ai_needs_human`（`backend/app/api/routers/tickets.py:42`），带 s 又带前缀，两头都不像。

`ai_status` 真实取值：`none`（默认 `:133`）、`queued`（`ticket_service.py:186/235/514`）、`processing`（`runtime.py:298`）、`done`（`writeback.py:97`）、`failed`（`runtime.py:632`）。`common/models.py:133` 的注释写的是 `running`——过期注释，代码里没有这个值，大屏按 `processing` 统计（`dashboard.py:130`）。

**没有状态机校验**，这条必须照实写。`TICKET_STATUSES`（`common/models.py:94`）只在健康检查里拼下拉框（`backend/app/api/routers/health.py:13,58`）。改工单那条路上：入参是自由字符串（`backend/app/schemas/tickets.py:24` 的 `status: Optional[str] = None`），service 直接 `setattr`（`ticket_service.py:257-274`，不校验值域也不校验迁移）。`pending → closed` 能过，`closed → pending` 能过，`"deleted"` 也能过。正确性靠"前端只给合法项"和"状态只从采纳/客服两个口子进"这两个软约束。

唯一硬编码的联动是 `closed_at`：

```python
# backend/app/services/ticket_service.py:278-281
if ticket.status == "closed" and ticket.closed_at is None:
    ticket.closed_at = datetime.now()
if ticket.status in ("processing", "resolved") and ticket.status != "closed":
    ticket.closed_at = None
```

第二行的 `!= "closed"` 是永远成立的冗余条件。要紧的是它只清 `processing/resolved`：关单后再改回 `pending`，`closed_at` 留着不清。大屏按 `func.date(Ticket.closed_at) == today` 统计今日关单（`dashboard.py:56`），回到 pending 的单仍被算成关单。这是真实口径污染。

### 2.4 `ai_contract.py`：AI 能说什么

`AGENTS`（`:13`）6 个名字，`AGENT_LABELS`（`:15-22`）中文名。被 `backend/app/api/routers/dashboard.py:13` 引入，`:197` 遍历生成"每 Agent 一行"，`:250` 给步进列表贴标签。加阶段必须同时改两处，漏了就是"有数据没名字"的空行。

契约 8 个结构：`ClassificationResult:37`、`ExtractedInfo:53`、`EvidenceItem:67`、`SolutionStep:79`、`RecommendationResult:86`、`TalkTrackResult:103`、`DepositResult:111`、`RoutingSuggestion:120`，外套 `AICard:129` 与 `AgentOutput:180`。

置信度钳制只有两处（`:47-50`、`:97-100`），公式都是 `max(0.0, min(1.0, float(v)))`，只管 `ClassificationResult.confidence` 和 `RecommendationResult.confidence`——只有这两值会进 `tickets.ai_confidence` 被当前端门槛。`TalkTrackResult.confidence:107` 不钳，它只进 `agent_steps.output`。

为什么钳而不抛错？模型的置信度是自我评估，1.7 不代表"它错了"，只代表"它不会打分"。钳完下游门槛（`writeback.py:29` 的 `CONFIDENT_THRESHOLD = 0.6`）还能用；抛错则整链失败、工单卡 processing。方向与文件头"宁可转人工，不许误导用户"一致：能降级就不要中断。

`need_human` 默认全 True（`:41`、`:90`、`:108`），等于"模型漏答就转人工"。三个 Agent 的启发式兜底各自独立置位：`agents.py:177`（置信度低于 0.55 或命中高优舆情词）、`agents.py:278`（无证据或置信度低于 0.5），最终 `writeback.py:101-103` 取三者或。

### 2.5 `ontology.py`：只有 5 个关系 code 是真的

`ENTITY_TYPES`（`:33-40`）6 类实体，`RELATION_TYPES`（`:42-48`）5 类关系，`ALL_TYPES:50`、`TYPE_LABELS:53-55` 生成三张 code→中文映射。前端不自己维护映射表（AGENTS.md 3.10）。

5 个真 code：`APPEARS_IN`、`INVOLVES_MODULE`、`OCCURS_ON`、`VERSION_RELATED`、`SOLVED_BY`。历史常量名 `APPLIES_TO_VERSION` / `REUSES_PATTERN` 在 `agent_service/app/graphrag.py:29-30` 被定义成**别名**，值指向真 code。所以写常量是安全的，危险的是把常量名字符串当 code 写进库——`relation_code` 只是 `String(64)`（`common/models.py:295`），无值域校验，写 `"REUSES_PATTERN"` 会安静插入、建出谁都查不到的孤儿边。查法：`relation_code` 不在这 5 个里的行。

`STATIC_ENTITIES`（`:60-111`）6 条业务线 + 10 个问题类别 + 9 个功能模块 + 3 机型 + 4 版本 + 6 方案模式；`STATIC_RELATIONS`（`:113-152`）37 条三元组带权重；`KNOWN_ISSUES`（`:155-171`）3 条"旧版本 bug 已修"，`known_issue_for()`（`:227-242`）把版本号切整数元组比大小。

**静态投影为什么能免查库**（`backend/app/services/ticket_service.py:67-74`）：它不查 `ontology_relations` 也不查 Neo4j，直接在 Python 里扫 37 条内存元组。前提是这 10 个类别的模块归属是静态知识，不会因用户报单而变。代价：本体管理页新增的关系不反映到工单详情，详情永远显示种子那一条。取舍是有意的——详情每请求多两跳网络，换来的只有一个中文短词。

`normalize_code()`（`:213-224`）三级：匹配合法 code 直接返回 → 静态实体按中文名精确匹配 → 兜底 `re.sub(r"[^a-z0-9]+", "_", text.lower())`。`name_of()`（`:205-210`）只覆盖静态清单，`auto_discovered` 的实体（`common/models.py:279` 的注释就是这三类来源）查它返回 None。

### 2.6 `llm.py`：唯一出口，失败返回 None

三个入口：`chat():131` 原始传输（带 tools 与 `response_format`）、`chat_json():179` 包装（拼两条消息、`json_mode=True`:192、抠 JSON:197）、`embed():202` 向量化。

**熔断**。`available`（`:88-90`）是两道门：`configured`（有 key 且模式非 mock，`:84-86`）+ 冷却到期。失败一次 `_mark_degraded()`（`:104-107`）把 `_degraded_until` 推到 60 秒后——这 60 秒内所有 `chat()` 在 `:141-142` 直接返回 `LLMResult(mode="mock", error="llm-unavailable")`，一次网络请求都不发。401/403 例外，`:117-118` 直接 break 不重试（key 错了重试三次只浪费 1.8 秒）。退避是线性 `0.6 * (attempt + 1)`（`:119`），次数取 `llm_max_retries + 1`（`config.py:83`）。

**网关必需的头**。`_http()`（`:92-102`）写死三个头，第三行是：

```python
# common/llm.py:99
"x-opencode-session": self.cfg.llm_session_header,
```

网关对 `POST /chat/completions` 强制要它，缺了直接 400 `MissingSessionID`；值任意非空即可，只做路由粘性，不是鉴权。默认 `"hm-ticket-agent"`（`config.py:81`）非空，开箱可用。**删这行，全系统立刻退化成 heuristic**，表现是 `mode` 变 mock + 日志一句 HTTP 400，容易被误判成 key 或模型名问题。

**embedding 不是三级瀑布**。任务书写"api → sentence-transformers → hash"，代码是按 `embedding_provider` 选一档再统一兜底：

```python
# common/llm.py:205-223 压缩
provider = (self.cfg.embedding_provider or "hash").strip().lower()
if provider == "api" and self.available:
    data = self._post("/embeddings", {...})
    if data and data.get("data"):
        return [d["embedding"] for d in data["data"]]
    _warn_once("api-embed", "Embedding API 失败，降级为本地哈希向量")
if provider in _LOCAL_ST_ALIASES:      # {"sentence-transformers","st","local",...}
    vecs = _sentence_transformer_embed(texts, model_name=..., device=...)
    if vecs:
        return vecs
return [hash_embedding(t, self.cfg.embedding_dim) for t in texts]
```

默认 `embedding_provider = "hash"`（`config.py:55`），两个 if 都不进。选 `api` 且网关挂了，**不会**再试 sentence-transformers（provider 仍是 `"api"`，过不了 `:213`），一路落 hash；选 `sentence-transformers` 则永不调 API。真实语义是"三选一 + 一个公共兜底"。想"有 API 用 API、没 API 用本地模型"得改这段。

**`hash_embedding` 的确定性**（`:249-257`）：`md5(g)` 取前 4 字节做下标、第 5 字节定符号、权重 `1 + log1p(len(g))`、最后 L2 归一。四件事保证离线可跑且跨进程一致——md5 是纯函数（与 Python 版本、进程、`PYTHONHASHSEED` 全无关，这就是不用内置 `hash()` 的原因）；下标与符号只从摘要字节取，无随机数；长度加权让长 n-gram 略重；归一化让余弦不受长度影响。`_ngrams()`（`:237-246`）取 1/2/3 元字符组，去空白与一组中文停用词（`:234`）。512 维来自 `config.py:61`，须与真模型维度对齐（bge-small-zh 正好 512），否则两批向量放不进同一矩阵。

副作用要清楚：hash 向量抓的是**字面重叠**，不是语义。"连不上 WiFi"与"网络无法连接"在 hash 空间相似度很低——默认配置下检索能跑但语义弱，这是 AGENTS.md 降级矩阵里"语义弱"的原话。

**`extract_json` 的平衡括号扫描**（`:40-69`）。模型常输出 `好的，结果如下：```json\n{...}\n``` 希望有帮助`。三步：先去围栏（`_FENCE_RE:26`，`:45-47`）；再从第一个 `{` 起深度计数，`{` 加一 `}` 减一，归零时截断（`:50-61`）；三个候选依次 `json.loads`，第一个成 dict 的返回（`:62-69`）。

为什么不能用正则？JSON 可嵌套。贪婪 `\{.*\}` 会吃到最后一个 `}`，把后面带大括号的解释也吃进来；非贪婪 `\{.*?\}` 会在第一个内层 `}` 处截断，`{"a":{"b":1}}` 直接废。括号计数是唯一能正确处理任意嵌套又不需要完整解析器的方案。它仍会被字符串里的 `{` 带偏（如 `{"text":"用 {x} 表示"}`），残骸由 `json.loads` 判死退回 None，上层降级。

**进程内缓存与"下完自动生效"**。`_ST_MODELS:267` 缓存单例（键 `(model, device)`），`_ST_FAILED:268` 缓存失败。`_blocked()`（`:273-282`）有特例：原因是 `cache-missing` 时，超过 `CACHE_RETRY_SECONDS`（120 秒 `:270`）就删记录重试——后台把权重下完，不重启进程也能用上真模型；其余原因永久拉黑到进程结束。`_warn_once()`（`:285-290`）保证同类告警只打一次。

`get_llm()`（`:440-444`）是模块级单例，`harness.py:143` 与 `vector_store.py:88` 都走它。单例不只省对象：熔断状态、token 累计、模型缓存全挂实例上，多实例就是多份熔断，网关挂了要被打 N 次才发现。

### 2.7 `db.py` / `config.py` / `security.py`

**SQLite 设置**（`common/db.py:24-43`）。连接参数 `check_same_thread=False` + `timeout=30`（`:27`）；`connect` 事件里四条 PRAGMA（`:34-41`）：

```python
cur.execute("PRAGMA journal_mode=WAL")        # 读写不互斥，backend/agent 多进程并发读
cur.execute("PRAGMA synchronous=NORMAL")      # 掉电可能丢最后一个事务，换写入速度
cur.execute("PRAGMA busy_timeout=30000")      # 写锁等 30 秒再报 database is locked
cur.execute("PRAGMA foreign_keys=ON")         # SQLite 默认不校验外键，必须手动开
```

最后一条最容易被忽略：不开它，`ForeignKey("tickets.id")` 写了也是注释，删工单不会拦孤儿事件。

`session_factory` 两个参数（`:53`）：`autoflush=False`（查前不偷偷 flush，避免半成品行被查出）、`expire_on_commit=False`（提交后还能读属性，否则接口返回触发一堆额外 SELECT）。`session_scope()`（`:57-66`）提交或回滚，Agent 侧全用它；`get_db()`（`:69-75`）只关不提交，提交交给路由（`tickets.py:76` 显式 `db.commit()`）。`_create_all_with_retry()`（`:78-105`）的注释记了条故障链：MySQL 端口通但业务库没起 → `init_db()` 抛错 → uvicorn 退出 → compose 重启 → 容器 IP 变 → nginx 上游失效 → 前端 502。重试（30 次 × 2 秒，`config.py:113-114`）在第一环切断它。

**`override=False`**（`common/config.py:14-23`）。import 期就 `load_dotenv(ROOT_DIR / ".env", override=False)`。这行解决一个隐蔽问题：`.env` 默认只进 `Settings` 实例，不进 `os.environ`，而 `runtime.py`、`tracing.py`、`ml/` 有一批 `os.getenv("HM_xxx")` 的就地开关。不灌一次就有"写进 .env 但某模块读不到"。

`False` 的意思是已存在的环境变量不覆盖，即优先级：显式环境变量 > `.env` > 类默认值。降级测试能生效全靠它——`tests/conftest.py` 用 `os.environ[...]` 强制覆盖，若这里是 True，`.env` 会顶掉测试的临时库 URL，pytest 连到真实库上。

**空串默认值的降级含义**（`config.py:45-51`）。五个空串不是"没配"，每个对应一条降级路径：`redis_url=""` → 幂等落 `processed_events` 表，唯一约束兜底（`idempotency.py:35-36,62-76`）；`kafka_bootstrap=""` → 内存总线，消费组语义不变；`neo4j_uri=""` → SQLite 镜像图；`milvus_uri=""` → 内存向量矩阵，接口不变语义变弱。`database_url` 有实值默认 `sqlite:///data/hm_ticket.db`，不在空串行列。

`env_prefix="HM_"`（`:28`）意味着环境里都要加前缀：`HM_REDIS_URL`、`HM_LLM_MODE`。`settings = get_settings()`（`:145`）在 import 时就实例化并建目录（`ensure_dirs:133-135`），所以第一次 import `common.config` 就会创建 `data/`——容器里挂载点没权限时，报错发生在 import 阶段，堆栈看着跟配置毫无关系。`env_bool():148-152` 认 `1/true/yes/on`。

**`security.py` 42 行**。`hash_password():15-16` 用 bcrypt `rounds=10`；`verify_password():19-23` 把 `ValueError/TypeError` 吞成 False（历史明文口令会让 `checkpw` 抛错，吞掉比 500 好）；`create_access_token():26-35` 签 HS256，payload 是 `sub`（user id 字符串）、`iat`、`exp`（默认 720 分钟 = 12 小时，`config.py:39`），可选 `extra` 塞 `role`/`username`（`auth.py:33`）；`decode_token():38-42` 把 `PyJWTError` 吞成 None，`backend/app/core/deps.py:23` 拿 None 就 401。

一个必须知道的事实：密钥默认值是硬编码开发串（`config.py:38` 的 `"hm-ticket-agent-dev-secret-please-change"`），`decode_token` 用的就是它。谁拿到仓库谁就能签 token。生产必须用 `HM_SECRET_KEY` 覆盖，而代码不会提醒你。

## 3. 一条真实调用链（建单 → AI 落库）

用规范 §4.1 那单：`WO202611270431`，标题"升级到3.2后连不上家里WiFi"，接口 369 ms 返回，96.8 秒后 AI 卡片齐全。

**① 路由进来**。`POST /api/tickets` → `tickets.py:68-78`。角色白名单只放 `admin`/`customer_service`/`content_ops`（`:73-74`），`svc.create_ticket`（`:75`）、`db.commit()`（`:76`）、返详情（`:78`）。

**② 取号**。`ticket_service.py:199` 的 `create_ticket` 套 5 次重试壳（`:206`），干活的 `_create_ticket_once`（`:219`）第一句就是 `ticket_no=next_ticket_no(db)`（`:221`）→ `common/ids.py:68`：日期（`:81`）、key（`:82`）、进程锁（`:84`）、行锁（`:88`）、无计数器行就播种子（`:94`）、SAVEPOINT 插行（`:96-97`）、算 seq（`:104-110`）、`db.flush()`（`:112`）、返回 `WO202611270431`（`:113`）。

**③ 建行 + 日志 + 登记事件**。`ticket_service.py:220-236` 造 `Ticket`，注意 `ai_status="queued"`（`:235`）——建单瞬间就把 AI 标成排队，前端轮询有东西可看。`flush()` 拿 id（`:237-238`），写 `OperationLog`（`:239-249`），`emit`（`:250`）。

**④ 拼事件**。`emit:184-187` → `enqueue_event`（`event_outbox.py:23-51`）：`snapshot_from_orm`（`common/events.py:110-133`）拍快照、`event_type_for`（`:154`）判 `before is None` → `ticket.created`、`build_event`（`:136-151`）生成 `WO…:ticket.created:1`（`:143`）、落 `TicketEventRow` `status="pending"`（`event_outbox.py:41-49`）。**此刻还没发消息**——outbox 的全部意义就在这里：工单与事件同事务，要么都成。

**⑤ 投递**。`dispatch_once`（`event_outbox.py:89-119`）每 0.4 秒（`:57`）按 id 升序取 50 条（`:95-104`），`publish_threadsafe(T.EVENTS)`（`:107`），成功标 `sent`（`:108-109`），失败 `attempts+1`，5 次后 `failed`（`:112-114`）。按 id 升序保证同工单事件不乱序。

**⑥ 入口幂等 + 定链路**。`runtime.py:248` 的 `handle_event`：拼键（`:252`）、`acquire(f"event:{key}", stage="orchestrator")`（`:261`）第一次 True，重复消息在 `:262-264` 被丢。查工单（`:265-267`），按库里状态定链路（`:273`），建 `AgentRun`（`:274-285`），改 `ai_status="processing"`（`:298`）记 `trace_id`（`:299`）。

**⑦ 逐站跑**。`chain_plan`（`graph.py:120-127`）给 `classify → extract → recommend → talktrack → writeback`；每站进 `runtime.py:355` 的 `_execute_stage`：键尾拼 stage（`:367`）、再 `acquire`（`:372`）、跑 Agent（`:384`）、写 `AgentStep`（`:406-423`）、产出塞回 payload（`:390-401`）。规范里的 26893/23660/34805/11366 ms 就是这四站。

**⑧ 写回**。`writeback.apply_result`（`:83`）：`ai_status="done"`（`:97`）、分类与置信度（`:98-100`）、转人工三者或（`:101-103`）、`_text()` 归一后写文本列（`:104-107`）、`ai_verdict` 归一（`:108-110`）、计量（`:119-120`）。这单落库 `ai_confidence=0.4`、`ai_need_human=true`、`ai_business_line` 空——分类置信度 0.28 低于 0.6，写回时把推荐置信度 0.40 顶上去，但转人工按"分类说需要人"置真。

## 4. 设计决策与反事实

| 决策 | 位置 | 不这么做会怎样（可观察） |
|---|---|---|
| 持久计数器 + 双水位取号 | `common/ids.py:28-58` | 删单重号 → 旧键把新单 `ticket.created` 判重 → `runtime.py:261` 丢弃 → 永久 `queued` |
| `version` 兼幂等键第三段 | `common/events.py:143` | 换时间戳：同秒两次更新同键，第二次变更被丢，前端看到"改两下只分析一次" |
| `processed_events` 单列唯一 + stage 编进键 | `common/models.py:204`、`idempotency.py:68` | 不编 stage：classify 与 recommend 同键互顶，第二站永远被当重复 |
| 分流读库里最新状态 | `runtime.py:273` | 按事件快照分流：积压期工单被改回处理中，闭环链照样跑，把未解决的单当已关单去沉淀 |
| 工单与事件同事务写 outbox | `event_outbox.py:23-51` | 先写库后发消息：中间挂掉则工单变了没事件；先发后写：消息指向不存在的工单，`runtime.py:268-271` 记 dropped |
| 阶段层再拼一次 stage | `runtime.py:367`、`idempotency.py:68` | 不拼：重投时 classify 已完成 recommend 未完成共用一个键，recommend 被误判重复，链断在第三站 |
| LLM 失败返回 None 不抛异常 | `common/llm.py:125-126,141-142` | 抛异常：每个 Agent 都得包 try，漏包一处整链 500 卡 processing |
| `x-opencode-session` 写死在客户端 | `common/llm.py:99` | 缺头 400 → 每次失败 → 熔断 → 全系统 heuristic，卡片全是模板话术 |
| md5 + 确定性符号 | `common/llm.py:249-257` | 用内置 `hash()`：`PYTHONHASHSEED` 每进程不同，同文档两进程向量不同，检索全乱 |
| 括号计数抠 JSON | `common/llm.py:50-61` | 贪婪正则吃掉后续大括号、非贪婪在内层 `}` 截断，两种都让 `json.loads` 失败 |
| 置信度钳进 [0,1] | `common/ai_contract.py:47-50` | 抛错则模型给 1.2 整链失败；不钳则 `ai_confidence=1.2` 污染门槛与大屏均值 |
| `load_dotenv(override=False)` | `common/config.py:21` | 改 True：`.env` 顶掉测试环境变量，pytest 连真实库，用例互污染 |
| 本体静态投影扫内存 | `ticket_service.py:67-74` | 改查图库：详情每请求多两跳网络；且本体页新增关系会让详情与图库不一致 |
| 空串代表降级而非未配置 | `common/config.py:45-51` | 把 `redis_url` 默认填 `redis://localhost`：本机没 Redis 时每次 acquire 先超时再落库，单阶段多 1~2 秒 |

## 5. 坑与陷阱

**5.1 删单重号，AI 静默不跑**。现象：新单建出来了、内容都对，`ai_status` 一小时都是 `queued`，agent 日志一行"重复事件丢弃：WO…:ticket.created:1"。根因：按当日计数取号，删单后号码回收，与历史幂等键撞车（`common/ids.py:30-34` 就是这段复盘）。修法：水位取"工单表最大号"与"幂等键最大号"的较大值（`:42-57`）。防复发：`tests/test_numbering.py:23-30` 显式造"删工单留幂等键"的场景。

**5.2 20 并发 3.27% 建单 500**。现象：`Duplicate entry 'WO202611270117' for key 'tickets.ix_tickets_ticket_no'`（`common/ids.py:74-76`）。根因：读-改-写没串行化，两个事务都读到 116 各写 117。修法：进程锁 + 行锁 + SAVEPOINT + 进程内水位（`:84-112`），service 层再 5 次撞号重试（`ticket_service.py:206-216`，只对含 `ticket_no` 的完整性错误重试 `:193-196`）。防复发：`tests/test_numbering.py:33-61`，8 线程 × 16 单断言号全不同。

**5.3 dict 塞进 TEXT 列，整条回流丢失**。现象：工单卡 `ai_status=processing`，`agent_steps` 五条成功，`ai_summary` 还空着。根因：模型把字段又包一层（`{segments:[…], talk_track:"…"}`），直接赋给 Text 列 `ai_talk_track`（`common/models.py:143`）→ 绑定失败 → 回流事务回滚。修法：`writeback.py:33-55` 的 `_text()` 四级压平，`_steps():58-71`、`_evidence():74-79` 同构归一。防复发：`tests/test_writeback_shapes.py:15` 断言双层包裹能解出 `"y"`，`:29-57` 用真实 `apply_result` 跑全包裹 payload。

**5.4 `ai_model` 恒为空串**。现象：所有行 `""`，大屏"模型"列空白（规范 §4.5）。根因：`writeback.py:113-118` 依次取 `payload["model"]`、`recommendation["mode"]`、`classification["mode"]`，三处都没有——runtime 从不写 `model`，`mode` 挂在 `AgentOutput` 上而非 `data` 里（`runtime.py:414`）。修法：从 `agent_steps.model` 或 `payload["trace"]["model"]` 取；此处截至本册仍未修。防复发：加一条"`ai_status=="done"` 时 `ai_model` 非空"的断言。

**5.5 `closed_at` 留脏值**。现象：关单再改回待处理，大屏"今日关单"仍算它。根因：`ticket_service.py:278-281` 只在改成 `processing`/`resolved` 时清空，改 `pending` 不清；大屏按 `func.date(Ticket.closed_at)` 统计（`dashboard.py:56`）。修法：任何非 closed 状态都清。防复发：关单 → 改回 pending → 断言 `closed_at is None`。

**5.6 注释写 `running`，代码写 `processing`**。现象：照 `common/models.py:133` 的注释写前端映射，`processing` 落 default 分支显示英文原值。根因：注释未随实装更新，真实值见 `runtime.py:298`。修法：以代码为准，五值 `none/queued/processing/done/failed`。防复发：注释里出现枚举值时配断言，或把枚举提成常量。

## 6. 与其他册的关系

**上游**：无。只依赖 SQLAlchemy / Pydantic / httpx / bcrypt / PyJWT / python-dotenv。`settings` 在 import 期实例化（`config.py:145`），是最早执行的代码之一。

**下游**：`02-后端业务API` 几乎每个 service 都 import `models`，`ticket_service` 直接用 `next_ticket_no`/`snapshot_from_orm`/`name_of`，`event_outbox` 直接调 `build_event`/`event_type_for`；`03-Agent编排` 读 `Topics`/`StageMessage`/`ProcessedEvent`；`04-Agent与Harness` 的 `AGENTS` 决定有哪些阶段，`HarnessTrace` 就是 `agent_steps.output.trace` 的形状；`05-检索与图谱` 的 5 个关系 code 决定能建哪些边，`embed()` 决定向量质量；`06-前端` 的字段与 `*_label` 全部来自 `ontology.TYPE_LABELS` 经 service 转发。

**改这里的波及面**：改 `models.py` 的列 → 无迁移工具，`init_db()` 只 `create_all`（`common/db.py:108-112`），必须删 `data/hm_ticket.db`，历史数据全丢。改幂等键格式 → 历史 `processed_events` 全失效，重复消费一遍。改关系 code → 图库与详情同时错。改 `llm.py` 的头或路径 → 全系统退化 heuristic，且 `ai_model` 为空会让人误以为只是模型没返回。

## 7. 自测 10 问

1. `tickets.version` 同时是哪两件事的依据？绕过 service 直接改 `status` 为什么会让事件被静默丢？
2. 工单号的三层并发安全各防哪种场景？SQLite 上为什么还要额外加进程内水位？
3. 删单后重新建单，只看工单表取号会发生什么？`processed_events` 在这件事里扮什么角色？
4. `processed_events` 为什么只有单列唯一？不把 stage 编进键，最先出问题的是哪两个阶段？
5. 15 个 JSON 列里哪三个住在 `tickets` 上？dict 塞进 `ai_talk_track` 报什么错、后果是什么？
6. `ai_need_human` 与 `needs_human` 各出现在哪一层？过滤器参数为什么叫 `ai_needs_human`？
7. 服务端有没有状态流转校验？没有的话，`closed_at` 两行联动漏了哪种情况？
8. `routing_chain()` 定义了却没人调用，真分流在哪一行、读哪个数据源？积压场景下两者会给出什么不同结果？
9. `embed()` 是三级瀑布还是"选一档 + 兜底"？`hash_embedding` 为什么不能用内置 `hash()`？
10. `load_dotenv(override=False)` 的 `False` 保护的是谁？把 `redis_url` 默认值改成 `redis://localhost` 会在本机引发什么可观察的变慢？
