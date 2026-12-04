# 差距补齐报告（P0/P1/P2 六项）

> 交付时间：2026-11-27　环境：conda `langchain_latest`（Python 3.11.15）、RTX 4060 Laptop 8 GB
> 对照对象：《基于Agent Harness的智能工单项目》六大技术亮点
> 本报告只写**做过并有证据**的事，没做到的单独列在「仍未落地」。

---

## 一、结论速览

| 项 | 原状态 | 现在 | 证据 |
|---|---|---|---|
| P0 真 Embedding | `hash`（md5 n-gram，无语义） | `bge-small-zh-v1.5` 本地 cuda | 区分度 +0.3032 → **+0.5003** |
| P0 真 Rerank | 只有加权公式，`rerank_provider` 无人读 | `bge-reranker-v2-m3` CrossEncoder 融合 0.65/0.35 | 加权 spread 0.0156 → CE **0.9815（62.9×）** |
| P1 真起 compose | 只做过 `config` 校验 | 编排仍然起不来（Docker 引擎缺失） | `docker compose config` 退出码 0，10 服务可解析 |
| P1 真跑 SFT | 只跑 `--dry-run` | **真训了 LoRA**，并定位到词表/步数两个真因 | `eval_lora_1.5b_e8.json`：4 项指标全 1.0（5 条 val） |
| P2 Langfuse | `langfuse_enabled` 无引用 | 三层 span 接线 + 关闭零开销 | 三状态探针：`disabled` / `missing-keys` / `ok` |
| P2 LangGraph | 依赖里有、代码里没有 | `graph.py` 单一真相源 + 运行时双模式 | 两模式各 38 passed，AgentStep 顺序逐行一致 |

自动化验证：`pytest` **38 passed / 14.03 s**（原 21 条 + 新增 `tests/test_graph_spec.py` 17 条）。

---

## 二、P0 向量层：从 hash 到 bge

**改了什么**

- `common/llm.py`：`sentence_transformer_embed()` 走 `load_sentence_transformer()`（cuda/CPU 自适应、按 `(model, device)` 缓存单例），失败一律返回 `None` 让上层降级 hash；新增 `is_model_cached_locally()` 支持 HF repo id **和本地目录**两种形态。
- `common/config.py`：`embedding_provider / embedding_model_local / embedding_device / embedding_dim` 四个字段真正被读取。

**实测**（`scripts/check_retrieval.py`，5 条候选，相关均值 − 无关均值）

| 向量层 | 区分度 |
|---|---|
| hash（mn5 n-gram） | +0.3032 |
| bge-small-zh-v1.5（512 维，cuda） | **+0.5003** |

**代价**：首次加载 20.7 s、启动时自动预热；显存 +0.1 GB。

---

## 三、P0 精排层：从加权公式到 CrossEncoder

**改了什么**

- `agent_service/app/retrieval.py`：新增 `load_cross_encoder / cross_encoder_scores / rerank_blend / _sigmoid`，融合式 `0.65 × CE + 0.35 × 归一化加权`；`HM_RERANK_PROVIDER=weighted|off` 保留原公式作降级。
- **超时预算拆两段**：加载 `rerank_load_timeout_seconds=180`、推理 `rerank_timeout_seconds=12`。早期把两者塞进同一个 12 s，冷启动首单必然超时 → 进程级回退加权，真模型一次都用不上。
- 失败原因六分类落库：`cache-missing / import-failed / load-failed / load-timeout / timeout / infer-error`；`cache-missing`、`load-failed` 允许 120 s 冷却后重试（模型下完不必重启）。
- `runtime.start()` 增加 `_warm_retrieval()` 后台线程预热，`/api/agent/status` 暴露 `retrieval_warmup` 实况。

**实测**（`scripts/check_retrieval.py`，故意把 5 条候选的加权分构造得很接近）

| 指标 | 纯加权 | CrossEncoder |
|---|---|---|
| 分数 spread | 0.0156（0.1886–0.2042） | **0.9815（0.0058–0.9872）** |
| 排序 | 1,2,3,4,5 | 1,2,4,3,5（重排） |
| 前两名命中真相关 | — | **是** |

**端到端对照**（同类工单：拍照搜题点击即闪退）

| 配置 | evidence（5 条） | 最终置信度 | 链路耗时 | tokens |
|---|---|---|---|---|
| hash + weighted | 0.4254 / 0.2545 / 0.2011 / 0.2010 / 0.1990 | 0.68 | 73 s | 62.7 K |
| bge + weighted | 0.4254 / 0.3018 / 0.2758 / 0.2757 / 0.2746 | 0.85 | 46 s（预热后） | 35.9 K |
| **bge + CrossEncoder** | **0.8738 / 0.8371 / 0.8369 / 0.8369 / 0.8368** | **0.91** | **44.9 s** | **31.6 K** |

第三行极差小是**语料退化**：闭环 demo 反复沉淀把它灌成 5 条近重复文档（同一工单族），CE 仍把真相关那条稳定顶到第一。
稳态推理 24 对 **99–107 ms**（首次含 CUDA 预热 3.0 s）。

---

## 四、P1 编排：真的起不来，如实记录

- `docker compose -f deploy/docker-compose.yml config --quiet` → **exit 0**，可解析服务 10 个：`neo4j redis kafka mysql backend web agent etcd minio milvus`。
- 引擎侧：`open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.` —— Docker Desktop 未启动/未安装 Linux 引擎，因此**四存储 + Kafka 的真实容器化验证没做**，本地全部走降级实现（SQLite + 内存总线 + 内存向量 + SQLite 镜像图）。

---

## 五、P1 数据飞轮：真跑了一次 LoRA

**数据**（`ml/export_dataset.py` 重跑，含本轮所有真工单）

```
sft_train 16 / sft_val 5 / dpo_train 16 / dpo_val 5，adopted 17 / rejected 4 / skipped 10
leakage_guard: 按 hash(ticket_no) 稳定切分，group 字段二次去重
```

**训练**（`ml/train_sft.py`，Qwen2.5-0.5B-Instruct + LoRA r=16/alpha=32，q/k/v/o_proj，bf16）

```
8 steps × 2 epoch，train_runtime 22.6 s
train_loss 3.618 → eval_loss 3.278，eval_mean_token_accuracy 0.4533
产物 ml/output/sft-lora-0.5b/adapter_model.safetensors（8,676,008 B）+ 2 个 checkpoint
```

**同口径评估**（`logs/eval_lora.py`，5 条 val，复用 `ml/evaluate.py` 的 `structure_ok / macro_f1 / parse_answer`）

| 指标 | LoRA-0.5B | heuristic |
|---|---|---|
| 结构合法率 | 0.8 | 1.0 |
| 业务线准确率 | 0.0 | **1.0** |
| 问题类别准确率 | 0.0 | **1.0** |
| 转人工准确率 | 0.8 | 0.8 |

**第一轮结论（0.5B + 无词表 prompt）**：训练链路完全跑通（能训、能存、能评），但只学到了**输出格式**，没学到标签词表 —— 模型把 `business_line` 写成「高」（从「优先级：high」抄来的）。

### 5.1 定位到的真因：prompt 没给枚举，不是「样本不够」

`ml/export_dataset.py:37` 原来的 system prompt 只写了「business_line（业务线 **code**）」，**从没列出 code 词表**。于是模型只能从 16 条样本里猜，输出「APP」「math」「拍照搜题」这类看似合理但不存在的值 —— 这是**格式约束缺失**，再多数据也学不会。

修法（`ml/export_dataset.py` 新增 `label_block()`）：从本体 `all_entity_codes()` 取 `business_line`(6) 与 `problem_category`(10)，把 `code(中文名)` 全量写进 system prompt。重导出后 prompt 尾部变成：

```
business_line 只能取以下 code：ai_tutor(AI 辅导)、mistake_book(错题本)、parent_control(家长管控)、photo_search(拍照搜题)、study_plan(学习计划)、video_course(视频课程)。
problem_type 只能取以下 code：audio_issue(声音异常)、battery_drain(耗电异常)、crash_on_launch(拍照闪退)、login_failed(登录失败)、ocr_misjudge(批改误判)、payment_issue(支付问题)、record_lost(学习记录丢失)、sync_failed(多端同步失败)、update_failed(升级失败)、video_stutter(视频卡顿)。
```

**同一批 5 条 val、同一个 1.5B、同样 2 epoch，只换 prompt：**

| 指标 | 1.5B（无词表） | 1.5B（有词表） | heuristic |
|---|---|---|---|
| 结构合法率 | 1.0 | 1.0 | 1.0 |
| 业务线准确率 | 0.0 | 0.0 | 1.0 |
| 问题类别准确率 | 0.0 | **1.0** | 1.0 |
| 转人工准确率 | 0.6 | 0.8 | 0.8 |

问题类别从 0 直接到 5/5，说明**词表注入是必要条件**；业务线仍 0 说明它还不是充分条件。

### 5.2 业务线为什么还是 0：训练步数不足（2 epoch = 16 步）

```
train  business_line: photo_search 6 / video_course 4 / parent_control 2 / ai_tutor 1 / mistake_book 1 / study_plan 1 / 空 1
val    business_line: photo_search 5
```

训练集里有 6 条 `photo_search`，但模型 5 条全预测成 `video_course` —— 2 epoch × 8 step = **16 步梯度**，对 1.5B 等于没训练，模型退化成「挑高频标签」。把 epoch 调到 8（64 步，`train_runtime 89.67 s`，`train_loss 2.024`）后，同一批 val **全部命中**：

```
[gen] {"business_line": "photo_search", "problem_type": "crash_on_launch", ...}   × 4
[gen] {"business_line": "photo_search", "problem_type": "ocr_misjudge", ...}      × 1
```

### 5.3 四配置消融（同一批 5 条 val，同口径）

| 配置 | 结构合法 | 业务线 | 问题类别 | 转人工 |
|---|---|---|---|---|
| 0.5B · 无词表 · 2 epoch | 0.8 | 0.0 | 0.0 | 0.8 |
| 1.5B · 无词表 · 2 epoch | 1.0 | 0.0 | 0.0 | 0.6 |
| 1.5B · **有词表** · 2 epoch | 1.0 | 0.0 | **1.0** | 0.8 |
| 1.5B · **有词表** · **8 epoch** | **1.0** | **1.0** | **1.0** | **1.0** |
| heuristic（基线） | 1.0 | 1.0 | 1.0 | 0.8 |

两个旋钮各自解决不同问题：**词表**解决「输出合法 code」（问题类别 0 → 1.0），**训练步数**解决「code 与工单的映射」（业务线 0 → 1.0）。换底座（0.5B→1.5B）单独用没用。

**诚实边界**：val 只有 5 条且全是 `photo_search`，`1.0` 不能当泛化结论；它的价值是**证明机制**——链路通、词表必需、步数必需，三者都做了才有效。要拿到可信指标，需要百级样本 + 分层 val（每个业务线 ≥10 条）。

---

## 六、P2 观测：Langfuse 三层 span

`agent_service/app/tracing.py`（220 行）+ `harness.py`（216 → 309 行，ReAct 逻辑零改动）：

- `harness.run()` 一个 agent span；`_loop` 每轮一个 `round.{n}` generation span（model / prompt_chars / text[:200] / latency_ms / tokens / 工具名 / degraded）；每次工具调用一个 `tool.{name}` span。
- 用 `client.start_as_current_observation(as_type=...)` 创建、用**持有的 span** `.update()` 收尾（不用 `update_current_span`，无活动 span 时会喷 Context error）。
- 关闭时零副作用：不 `import langfuse`、不连网。

**三状态实测**（`logs/probe_langfuse.py`）

| 配置 | enabled | reason | langfuse 已 import |
|---|---|---|---|
| `HM_LANGFUSE_ENABLED=false` | False | `disabled` | 否 |
| 开启但缺 key | False | `missing-keys` | 否 |
| 开启有 key、host 不可达 | True | `ok` | 是（导出失败只刷 SDK 日志，不阻塞） |

> 附带事实：`common.config.settings` 是模块级单例，改 `.env` 必须重启进程 —— 一个进程只有一种追踪配置，这是设计不是缺陷。

---

## 七、P2 编排：LangGraph 真的接上了

**结构**：`agent_service/app/graph.py`（206 行）是唯一真相源 `GRAPH_SPEC` —— 6 节点（classify/extract/recommend/talktrack/deposit/writeback，各带 topic + 独立消费组）、4 条边、3 条链路、1 个分支表；`STAGE_TOPICS`、`chain_plan()`、`next_stage()`、`RESULT_TOPIC/GROUP` 全部**派生**，加阶段只改一处。

**条件边**：`route_after_classify(state)` 纯函数，只读 `chain` 与 `verdict`，不读 payload、不调模型；`chain_key()` 兼容 `{"resolved": true}` 与 `{"verdict": {"resolved": true}}` 两种形状（历史上调用方顺手塞整个 payload，会让「未解决」走沉淀）。

**运行时双模式**（`runtime.py` 491 → 712 行）

| 能力 | `langgraph`（默认） | `topic` |
|---|---|---|
| 执行位置 | 进程内 StateGraph 跑整链 | 逐站 publish，消费者接力 |
| 跨容器按阶段扩容 | 不支持（只订阅 events + result） | 支持（`compose scale agent=N`） |
| checkpoint | `HM_LANGGRAPH_CHECKPOINT=sqlite` → `data/langgraph.db` | `processed_events` 幂等表 |
| 双重执行 | 节点内禁 publish，图内直调 `handle_result` | 天然一次一投 |
| 成环 | `recursion_limit=20` 拦截 | 无环 |

**验证**：两模式 `pytest` 各 38 passed（14.03 s / 13.5 s），`AgentStep` 顺序逐行一致 —— `['classify','extract','recommend','talktrack','writeback']`、`['classify','deposit','writeback']`；sqlite 模式真建出 `data/langgraph.db`。

**新增回归**：`tests/test_graph_spec.py` 17 条（派生一致性、链计划、条件边纯性、topic 唯一、recursion_limit 上界、`status()` 契约）。

**端到端**（langgraph + sqlite + bge + CE，WO202611270002）

```
建单 0 ms → t+2.0s processing → t+46.4s done → pending_confirm
推荐链 5 阶段全 live：classify 10.3s/4790tok · extract 12.1s/7228 · recommend 13.9s/11142 · talktrack 8.6s/8431
采纳 → 内容运营-搜题组/李内容；关单 → closure 6 s，verdict=resolved，next=deposit
知识库 history_case 12 → 13（沉淀生效）
```

---

## 八、P1 真中间件 + 三容器（Docker 起来之后补的第二轮）

原文项目的「消息队列层 / 四存储 / 三容器独立部署」这一段，在 Docker 引擎可用后已真跑通。

### 8.1 五个中间件全真（不是 fallback）

| 组件 | 镜像 | 宿主端口 | 首次拉起时踩到的坑 | 现在 |
|---|---|---|---|---|
| MySQL | `mysql:8.4` | 13306 | 宿主 3306 被本机 MySQL 9.3 占着 | 8.4.11，20 张表 |
| Redis | `redis:7-alpine` | **16379** | 6379 被同机另一个项目的 Redis 占着（WSL2 端口代理，`Get-NetTCPConnection` 里看不到，会「连上了但不是我们的实例」） | 幂等键真写进 `hm-ticket-redis-1` |
| Kafka | `apache/kafka:3.8.0` | 29092 | 默认只 advertised `kafka:9092`，宿主进程解析不了服务名 | 双监听，宿主 29092、容器内 9092 |
| Neo4j | `neo4j:5.26-community` | 7687 | 镜像从来没被灌过数据（见 8.3） | 38 节点 / 47 关系，与账本一致 |
| Milvus | `milvusdb/milvus:v2.4.15` | 19530 | 代码里 `self._milvus = None` 是死字段（见 8.3） | 集合 `hm_knowledge_chunks`，14 行 dim=512 |

硬证据（命令都可重放）：

```
kafka-consumer-groups.sh --group hm-ticket.hm-orchestrator --describe
  hm.ticket.events partition 0  CURRENT-OFFSET 2  LOG-END-OFFSET 2  LAG 0  HOST /172.26.0.11
docker exec hm-ticket-redis-1 redis-cli dbsize            → 8（全是 hm:idem:* 阶段键）
neo4j: MATCH (n) RETURN count(n) → 38 ; MATCH ()-[r]->() → 47
milvus: hm_knowledge_chunks rows=14 dim=512 metric=COSINE
```

### 8.2 三容器独立部署（backend / agent / web）

`backend` 与 `agent` 共用 `deploy/Dockerfile.backend`，区别只在启动命令与环境变量；`web` 是 nginx 托管前端并把 `/api` 反代到 backend。

```
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.p1-local.yml up -d --wait backend agent web
hm-ticket-backend-1  Up (healthy)  8000->8000
hm-ticket-agent-1    Up (healthy)  8100->8100
hm-ticket-web-1      Up (healthy)  8080->80
```

容器形态下的分工是**真隔离**：backend 设 `HM_AGENT_EMBEDDED=false` 只写事件，agent 设 `=true` 消费事件并跑 LangGraph；`backend/app/core/agent_bridge.py:37` 通过 `HM_AGENT_API_URL=http://agent:8100` 查运行状态（实测 backend 的 `/api/agent/status` 是转发结果，不是本地实例）。

容器内也是真模型（CPU）：
`retrieval_warmup = {"embedding":{"status":"ok","model":"/models/bge-small-zh-v1.5","dim":512,"latency_ms":5043.8},"rerank":{"status":"ok","model":"/models/bge-reranker-v2-m3","device":"cpu","latency_ms":1501.9}}`

模型不烤进镜像，用只读卷挂载（`${HM_MODELS_DIR}:/models:ro` + `hf-cache:/root/.cache/huggingface`），镜像默认瘦身；要真模型就 `WITH_LOCAL_MODELS=1`（见 `deploy/requirements-local.txt`，CPU 版 torch）。

容器内整链实测（`HM_BASE=http://127.0.0.1:8000 logs/flow_demo.py`）：

```
建单 → recommend run 53.3 s / 26391 tok / 5 steps → conf 0.92
采纳 → 内容运营-搜题组/李内容
关单 → closure 13.5 s / 4354 tok / 3 steps → verdict=resolved → deposit
知识库 15 docs；milvus_rows 14；Kafka LAG 0；Redis 8 个阶段幂等键
```

### 8.3 这一轮修掉的三个「静默失效」

| # | 症状 | 根因 | 修法 |
|---|---|---|---|
| 1 | 一填 `HM_KAFKA_BOOTSTRAP` 就 `AttributeError: 'KafkaBus' object has no attribute 'bind_loop'`；即使补上，消息也永远没人消费 | `main.py:88` 调 `bind_loop` 但 `BaseBus` 没声明；`KafkaBus.subscribe()` 立刻起线程，而 `_running=False` → 线程秒退 | `BaseBus.bind_loop` 给默认空实现；`KafkaBus` 只登记订阅，消费线程延到 `start()` 才起；`stats()` 补 `processed/failed/workers/topics` |
| 2 | 文档写「可按 MILVUS_URI 切 Milvus」，实际运行态永远 `backend=memory` | `vector_store.py` 里 `self._milvus = None` 是从没被赋值的死字段，零 Milvus 代码 | 实现 `MilvusVectorStore`（Milvus 只存 id+vector，元数据回查关系库；签名变化全量重建；连不上降级内存） |
| 3 | `graph.backend=neo4j` 且报 `entities=38 relations=47`，但 Neo4j 里 **0 节点 0 关系** | ① `sync_mirror()` 全仓无人调用；② 关系 MERGE 用 `code:$a` 却传 `from_entity_id`（id≠code，边全丢）；③ `stats()` 拿关系库账本数字冒充镜像规模 | 修 `sync_mirror`（id→code 映射 + 批量 MERGE）；新增 `maybe_sync_mirror()` 按 (实体数,关系数) 签名懒同步；`stats()` 新增 `neo4j_mirror`（真去 Neo4j 数）与 `mirror_sync` |

第 3 条是最值得记的：**「状态字段说 healthy、实际是空的」比直接报错更贵**——如果不是拿 `probe_stack.py` 去数 Neo4j 的节点，这个洞会一直「看起来同步成功」。

### 8.4 压测（Locust 20 并发 / 40 s）暴露的并发 bug

原文把 Locust 列在飞轮最后一环；这里真跑了一遍，**第一次就抓到 500**。

| 指标 | 修复前 | 修复后 |
|---|---|---|
| 总请求 | 367 | 382 |
| 错误 | **12（3.27%）`POST /api/tickets` 建单失败 500** | **0（0.00%）** |
| 聚合 p50 / p95 / p99 | 24 / 470 / 3000 ms | 21 / **150** / **360** ms |
| `GET /api/agent/status` p95 | 3000 ms（转发打满 3 s 超时） | 370 ms |
| `POST /api/tickets` p95（成功样本） | 100 ms | 64 ms |

两个根因都不是「压测参数问题」：

1. **工单号读-改-写竞态**：`common/ids.next_ticket_no` 两个事务同时读到 116 并各自写 117 →
   `Duplicate entry 'WO202611270117' for key 'tickets.ix_tickets_ticket_no'`。
   修法三层：进程内 `_SEQ_LOCK` + MySQL `SELECT … FOR UPDATE` + SQLite 无行锁时用进程内高水位
   `_SEQ_HIGH`（否则锁只保证串行，保证不了可见性——两个线程照样读同一个旧值）；
   首次建计数器行用 SAVEPOINT 兜主键冲突；`create_ticket` 再对「撞号」做 5 次有限重试。
   回归测试 `tests/test_numbering.py::test_concurrent_numbering_is_unique`（8 线程 × 16 单，实测先复现后通过）。
2. **`/api/agent/status` 每调一次就真去数一遍 Neo4j 节点 + Milvus 行数**（Milvus `count(*)` 在 Strong 一致性下约 400 ms）
   → backend 转发 3 s 超时。修法：`neo4j_counts(max_age=5)` 与 `MilvusVectorStore.stats(max_age=5)` 各加 5 s TTL 缓存，
   规模变化时主动失效。

顺带补了两处：

- **`aiosqlite` 缺失**：容器里 `SqliteSaver 不可用，自动降级 MemorySaver：No module named 'aiosqlite'` ——
  降级链本身是对的，但「sqlite checkpoint」这条能力在容器里其实没生效。已加进 `deploy/requirements.txt`，
  重启后实测 `orchestrator langgraph / sqlite`。
- **`/api/knowledge/stats` 显示 `chunks: 0`**：backend 进程从不做检索，`_entries` 永远空；
  现在 `chunks` 回落到 Milvus 实数，另给 `local_entries` 表明「本进程缓存了几条」，不再让页面看着像丢数据。

**压测后必须清场**：424 张压测单每张都会真跑一次 LLM（414 张在飞 = 数小时 CPU + 数百万 tokens）。
`logs/cleanup_loadtest.py` 只删标题带 `#xxxx` tag 的行，`--apply` 才真删，并连带清 agent_runs/agent_steps/operation_logs/ticket_events。

---

## 九、仍未落地（不粉饰）

1. **1.5B SFT 的泛化结论**：val 只有 5 条且全同一业务线，四项 1.0 只证明机制通了，不证明泛化。
2. **真 Rerank 的规模化验证**：只有 5 条候选的小样本证据，没有百级候选的 P95 延迟曲线（当前 24 对/100 ms，够用但不构成压测结论）。
3. **GPU 容器**：容器内目前是 CPU 推理（embedding 预热 5.0 s、rerank 1.5 s）；要 GPU 需 NVIDIA Container Toolkit，未验证。
4. **多模态 / 语音**：原文只作为后续规划，本仓也没有实现，属共同空白。
5. **DPO 只有训练证据**：`ml/output/dpo-lora-0.5b`（8 步 ×2 epoch、`rewards/accuracies 1.0`、`margins 1.607`）——
   同 SFT 一样卡在样本量（16 条偏好对），没有「DPO 后是否更好」的独立评估集。

---

## 十、可重放命令

```powershell
$py = 'C:\Users\28321\anaconda3\envs\langchain_latest\python.exe'
$env:PYTHONPATH='.'

& $py -m pytest -q                                   # 39 passed
& $py logs\probe_stack.py                             # 五个中间件各取一份硬事实
& $py logs\container_status.py                        # 三容器形态：warmup/vector/graph/bus/idem
& $py scripts\check_retrieval.py                      # 向量层/精排层量化对照
& $py logs\env_selfcheck.py                           # .env 解析 + 图派生一致性
& $py logs\ab_verify.py                               # 端到端建单→证据分数→run 明细
$env:HM_BASE='http://127.0.0.1:8000'; & $py logs\flow_demo.py   # 容器形态整链
& $py logs\flow_demo.py                               # 宿主形态整链（8010）
& $py logs\probe_langfuse.py                          # 追踪三状态
& $py ml\export_dataset.py                            # 重新导出飞轮数据
& $py ml\train_sft.py --model C:/Users/28321/models/Qwen2.5-0.5B-Instruct --epochs 2 --batch 1 --max-len 1024
& $py ml\train_dpo.py --model C:/Users/28321/models/Qwen2.5-0.5B-Instruct --init ml/output/sft-lora-0.5b --epochs 2 --beta 0.1
& $py logs\eval_lora.py                               # 同口径对照 heuristic

# 压测（20 并发 / 40 s）与压测后清场
& $py -m locust -f deploy\locustfile.py --host http://127.0.0.1:8000 --headless -u 20 -r 5 -t 40s --only-summary
& $py logs\cleanup_loadtest.py --apply                # 只删标题带 #xxxx tag 的压测单
```

容器编排：

```powershell
docker compose -f deploy\docker-compose.yml -f deploy\docker-compose.p1-local.yml up -d --wait mysql redis kafka neo4j milvus
docker compose -f deploy\docker-compose.yml -f deploy\docker-compose.p1-local.yml up -d --wait backend agent web
docker compose -f deploy\docker-compose.yml config --quiet    # exit 0
```

