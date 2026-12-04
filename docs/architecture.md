# 架构说明

## 1. 五层分层

| 层 | 职责 | 代码 |
|---|---|---|
| 接入层 | JWT 鉴权、请求上下文（trace_id）、静态前端托管 | `backend/app/main.py`、`backend/app/core/deps.py` |
| 业务层 | 工单/值班/派单/知识/本体/技能/看板 六域 API | `backend/app/api/routers/*`、`backend/app/services/ticket_service.py` |
| 智能层 | 五 Agent + 回流消费者 + Harness + 三路检索 + GraphRAG | `agent_service/app/*` |
| 数据层 | MySQL/Redis/Milvus/Neo4j，本地可降级为 SQLite/内存 | `common/db.py`、`vector_store.py`、`graphrag.py`、`idempotency.py` |
| 运维层 | Compose 编排、LiteLLM 网关、Langfuse、Locust | `deploy/*` |

```
工单写入 ──► 事务内登记 TicketEvent(outbox) ──► OutboxDispatcher ──► Topic: hm.ticket.events
                                                                        │
                                       ┌────────────────────────────────┘
                                       ▼
                            orchestrator（建 AgentRun、选 chain）
                                       │
              ┌────────────────────────┴─────────────────────────┐
              ▼ 推荐链                                            ▼ 闭环链（status=closed）
        classify → extract → recommend → talktrack          classify → 判真解决
              │                                                   ├─ resolved → deposit（沉淀经验）
              └──────────────► result ◄──────────────────────────┘ └─ not → talktrack
                                 │
                                 ▼
                       writeback（唯一写回点）──► 工单 AI 卡片 + OperationLog + AgentRun 收尾
```

## 2. 为什么 Agent 之间不互相调用

- 文章口径：Agent 之间不直接调用，全靠 Topic 传递，独立消费独立扩容。
- 实现：每个阶段订阅自己的 topic（独立 group），处理完把 `StageMessage` 投到下一阶段。阶段内部若要「多步思考」，用 Harness 的 tool-calling 循环（最多 `agent_max_rounds` 轮），不跨 Agent。
- 收益：任何一段可以单独扩容/重启；某段失败只影响该 topic 的积压，不会把整条链路拖死；`AgentStep` 天然形成可观测的轨迹。

## 3. 确定性路由 vs 模型判断

| 决策 | 谁做 | 代码 |
|---|---|---|
| 走推荐链还是闭环链 | 状态机（`status == closed`） | `runtime.chain_plan` |
| 闭环后是沉淀还是补话术 | 规则判定（正/负向词表 + 置信度） | `agents.judge_closure` |
| 派给哪个角色/团队 | 派单规则表 + 值班表 | `ticket_service.match_routing / duty_user_for` |
| 业务线、问题类别、方案、话术 | 大模型（Harness）或 heuristic 兜底 | `agents.py` 各 Agent |

原则：**会算错的交给模型，会算账的交给代码**。

## 4. Agent Harness

```python
harness = AgentHarness(agent="recommend", system=..., tools=build_tools(db, snapshot, "recommend"))
result = await harness.run(task, fallback=lambda: recommend_heuristic(...), fallback_reason="llm-unavailable")
# result: data / text / mode(live|heuristic) / tokens / rounds / tool_calls / degraded / degrade_reason / steps
```

- 工具箱：`vector_search`、`graph_query`、`ticket_query`、`load_skill`、`read_knowledge_doc`、`request_human`。
- 框架控制：`asyncio.wait_for` 控超时、`max_rounds` 控轮数、任何异常/超时/超轮数统一 `_degrade()` 走兜底并在 `steps` 里留痕。
- Skill 渐进加载：`prompt_block()` 只给「slug + 一句话简介」，模型需要时调 `load_skill` 拿正文；技能发布后 `registry.invalidate()`，下一单立即生效（TTL 缓存兜底多实例场景）。

## 5. 三路混合检索

`score = weight × semantic × 0.7 + lexical × 0.2 + quality × 0.06 + graph_bonus(0.05)`

| 路由 | 权重 | 来源 |
|---|---|---|
| business_doc | 0.2 | 知识库业务文档（`KnowledgeDoc.doc_type=business_doc`） |
| user_supplement | 0.5 | 工单 `extra_info`（设备/版本/报错码/复现步骤/影响范围） |
| history_case | 0.3 | 已沉淀历史工单经验（`history_case`） |

- 先 Embedding 语义召回 `rag_top_k`，再按综合分 rerank 取 `rag_rerank_top_n`，最后把每条候选转成 `evidence[{source_type, title, snippet, score}]` 交给模型——**方案必须建立在证据上**，这也是前端 AI 卡展示证据链的原因。
- 图谱加成：候选命中的问题类别若与业务线存在 `APPEARS_IN` 边，加权 0.05。

### 5.1 三层可插拔：召回 → 精排 → 兜底

| 层 | 开关 | 实现 | 真实路径 |
|---|---|---|---|
| 召回 | `HM_EMBEDDING_PROVIDER` | `hash`（md5 字符 n-gram）/ `sentence-transformers`（本地 bge）/ `api`（网关无 /embeddings，走不通） | bge-small-zh-v1.5，512 维，cuda |
| 精排 | `HM_RERANK_PROVIDER` | `local` CrossEncoder / `weighted`（纯公式）/ `off` / `api`（未实现） | bge-reranker-v2-m3，2.3 GB，cuda |
| 融合 | `HM_RAG_RERANK_CE_WEIGHT` + `_WEIGHTED_WEIGHT` | `0.65 × CE + 0.35 × 归一化加权` | 两个权重必须和为 1，否则排序区间会漂 |

**超时预算拆成两段**（踩过的坑）：模型加载走 `rerank_load_timeout_seconds=180`，单次推理走 `rerank_timeout_seconds=12`。早期把「加载 + 推理」塞进同一个 12s 预算，冷启动首单必然超时 → 进程级回退加权，真模型一次都用不上。稳态实测 24 对 99–107 ms；`warmup` 在 `runtime.start()` 后台线程预加载，避免首单吃掉 20s 加载时间。

失败降级链路：`cache-missing / import-failed / load-failed / load-timeout / timeout / infer-error` 六种原因都会记录并**整条回退加权**，`retrieve()` 永不抛异常；其中 `cache-missing`、`load-failed` 允许 120s 冷却后重试（模型下完不必重启进程）。

### 5.2 实测对照（同一类工单：拍照搜题点击即闪退）

| 配置 | evidence 分数（5 条） | 极差 | 最终置信度 | 链路耗时 |
|---|---|---|---|---|
| hash + weighted（原始） | 0.4254 / 0.2545 / 0.2011 / 0.2010 / 0.1990 | 0.2264（4 条挤在 0.199–0.201） | 0.68 | 73s |
| bge + weighted | 0.4254 / 0.3018 / 0.2758 / 0.2757 / 0.2746 | 0.1508（组内仍挤） | 0.85 | 107s → 46s（预热后） |
| bge + CrossEncoder | 0.8738 / 0.8371 / 0.8369 / 0.8369 / 0.8368 | 0.0370（同类文档之间），真相关稳定排第一 | 0.91 | 44.9s |

`scripts/check_retrieval.py` 的单项量化（5 条候选，加权分故意构造得很接近）：加权 `spread=0.0156`，CE `spread=0.9815`（放大 62.9×），CE 重排 `[1,2,4,3,5]`，前两名命中真相关 = 是。召回层单独看：相关均值 − 无关均值，hash `+0.3032` → bge `+0.5003`。

> 注意：上表第三行的极差小，是因为闭环 demo 反复沉淀把语料灌成了 5 条近重复文档（同一工单族），属语料退化而非精排失效——CE 仍把「真相关」那条顶到第一。

## 6. GraphRAG 本体

- 6 类实体：业务线 / 问题类别 / 功能模块 / 设备型号 / 应用版本 / 方案模式。
- 5 类关系：`APPEARS_IN`（问题出现于业务线，核心边）、`INVOLVES_MODULE`、`OCCURS_ON`、`VERSION_RELATED`、`SOLVED_BY`。
- 以「问题类别」为枢纽：`cross_line_problems()` 找出同时出现在 ≥2 条业务线的问题——这正是客服/产研最想看到的那类反复 Bug。
- 新类别自动发现：classify 阶段若产出的问题类别不在实体表里，`discover_problem()` 建实体 + 建 `APPEARS_IN` 边 + 写审计，前端图谱页直接可见（`status=auto_discovered`）。
- 后端优先 Neo4j；未配置时用 SQLite 镜像表实现同样的 `neighbors/context_for/cross_line_problems`，接口与返回结构一致。

## 7. 幂等与一致性

| 场景 | 机制 |
|---|---|
| 同一事件重复投递 | `TicketEvent.idempotency_key = ticket_no:event_type:version` 唯一约束 |
| 同一阶段重复消费 | `IdempotencyStore.acquire(f"{stage}:{key}")`，Redis SETNX 或 `processed_events` 唯一约束 |
| 工单号不重号 | `SystemSetting` 持久计数器（`ticket_seq:WO<yyyymmdd>`），首次按「工单表最大序号 + 幂等键里最大序号」双水位初始化——否则删单后重号会被旧幂等键当成重复事件，AI 永远不跑 |
| 多 Agent 并发写同一工单 | 只有 `writeback` 写工单 AI 字段；其余 Agent 只投消息 |
| 事件不丢 | outbox：与业务写库同事务登记，后台线程投递，失败重试 5 次后标 `failed` 可人工补投 |
| 闭环判定口径 | `ai_verdict` 存 `resolved/unresolved/unknown` code，读取侧 `verdict_code()` 兼容历史布尔值（`'1'/'0'`），前端只认 label |

## 8. 降级矩阵

| 依赖 | 缺失时的行为 | 影响 |
|---|---|---|
| Kafka | 内存总线（同 topic/group 语义） | 单机可用，不能跨进程/跨机 |
| Redis | 幂等退化到 DB 唯一约束 | 性能略降，语义不变 |
| Neo4j | SQLite 镜像图 | 大图性能下降 |
| Milvus | 内存向量矩阵（hash embedding） | 语义质量下降，可切 api/sentence-transformers |
| LLM | heuristic 兜底，`mode=heuristic` | 方案趋于模板化，但链路与卡片完整 |

## 9. 观测

- `AgentRun/AgentStep`：一次链路一行 run、每阶段一行 step（模型、token、耗时、工具轨迹）。
- `/api/dashboard/agents`：按 Agent 聚合成功率、P95、最近处理；叠加 Agent 服务实时状态（`agent_bridge.agent_health()`）。
- Langfuse：`agent_service/app/tracing.py` 进程内上报（`harness.run` 一个 agent span，`_loop` 每轮一个 `round.{n}` generation span，每次工具调用一个 `tool.{name}` span）；`HM_LANGFUSE_ENABLED=false` 时整条链路 no-op，不 import langfuse、不连网。`deploy/litellm-config.yaml` 另配了网关侧 `success_callback`，两层可并存。
- 指标纠偏：`scripts/fix_metrics.py` 会把进程挂起/中断造成的异常耗时截断，避免污染大屏（实测过一次 3 小时挂起把 P95 拉到 11 分钟）。

## 10. 编排层：双模式（LangGraph / Topic）

编排的真相源只有一份：`agent_service/app/graph.py` 的 `GRAPH_SPEC`。`runtime.STAGE_TOPICS`、`chain_plan()`、`next_stage()`、`RESULT_TOPIC/GROUP` 全部由它派生 —— **加一个阶段只改 `GRAPH_SPEC` 一处**。

```mermaid
flowchart TD
    S([ticket.created / ticket.updated]) --> C[classify]
    C -->|chain=recommend| E[extract]
    C -->|closure + resolved| D[deposit]
    C -->|closure + unresolved| T[talktrack]
    E --> R[recommend]
    R --> T
    T --> W[writeback]
    D --> W
    W --> END([ai_status=done])
```

- 条件边 `route_after_classify(state)` 是**确定性纯函数**：只读 `state["chain"]` 与 `state["verdict"]`，不读 payload、不调模型、无副作用，同一入参重复调用结果一致。
- `chain_key()` 同时接受 `{"resolved": true}` 与 `{"verdict": {"resolved": true}}` 两种形状 —— 历史上调用方顺手把整个 payload 塞进来，会导致「未解决却走沉淀」这种静默错分。

| 能力 | `HM_ORCHESTRATOR=langgraph`（默认） | `HM_ORCHESTRATOR=topic` |
|---|---|---|
| 执行位置 | 进程内 `StateGraph` 跑完整条链 | 逐站 publish 到阶段 topic，各消费者接力 |
| 跨容器按阶段扩容 | 不支持（只订阅 `hm.ticket.events` + `hm.agent.result`） | 支持（`compose scale agent=N`） |
| checkpoint 跨重启 | 需 `HM_LANGGRAPH_CHECKPOINT=sqlite`（否则 MemorySaver 随进程丢） | 由 `processed_events` 幂等表承担 |
| 额外中间件 | 无 | Kafka/内存总线 |
| 失败语义 | 单阶段失败 → `_mark_failure` + DLQ + 整链中断 | 同左（逐字一致） |
| 双重执行风险 | 节点内禁止 publish，图内 writeback 直接调 `handle_result` | 消费者天然一次一投 |
| 死循环防护 | `recursion_limit=20`，成环 → GraphRecursionError → failed + DLQ | 无环（线性 plan） |

实测（本轮）：`langgraph` 21 passed / 13.61s、`topic` 21 passed / 13.53s，两模式 AgentStep 顺序逐行一致 —— `recommend: ['classify','extract','recommend','talktrack','writeback']`、`closure: ['classify','deposit','writeback']`。

加阶段的正确顺序：① `GRAPH_SPEC["nodes"]` 加节点（topic + 独立消费组）② `chains` 插进对应链路 ③ 需要分支就补 `branches` ④ `agent_service/app/agents.py` 实现子类且**必须带 heuristic 兜底**。`tests/test_graph_spec.py` 会同时校验派生一致性、链计划、条件边纯性与 topic 唯一性，漏改一处直接红。

