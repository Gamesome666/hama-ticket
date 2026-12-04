# 蛤蟆工单 · Hama Ticket

**An Agent-Harness-Based Intelligent Ticketing Platform**｜基于 Agent Harness 的智能工单平台

工单进来页面立刻返回，五个 Agent 在后台靠消息总线接力，把「业务线分类 + 问题类别 + 置信度 + 推荐方案 + 安抚话术」写回工单 AI 卡片，客服一键采纳即自动派单；已关单的工单则走「闭环判定 → 经验沉淀 / 分类话术」链路，沉淀回知识库参与下一轮检索。

- 业务背景、五个 Agent、双链路、三路混合检索、GraphRAG 本体、技能热更新、数据飞轮与微调、四存储分层，逐条对应原文（见下方「与原文的功能对照」）。
- 后端 FastAPI + SQLAlchemy，Agent 层独立可拆分（LangGraph 单一 spec 派生），前端 React + Ant Design；既可本地零中间件跑通（SQLite + 内存总线 + 内存向量 + SQLite 镜像图），也可 Docker Compose 一键起四存储与三容器。

| 项 | 内容 |
|---|---|
| 项目名 | **蛤蟆工单**（英文 **Hama Ticket**） |
| 仓库 | <https://github.com/Gamesome666/hama-ticket> |
| 技术栈 | FastAPI · SQLAlchemy · LangGraph · Kafka / Redis / Neo4j / Milvus · React 18 + AntD 5 |
| 形态 | A 单机零依赖（全部自动降级）／ B 五中间件全真 + 三容器 |
| 验证 | `pytest -q` 全绿；`e2e_check` / `e2e_closure` 两条真 LLM 链路 ALL PASS（见 §6） |

> **命名说明**：项目叫「蛤蟆工单 / Hama Ticket」。代码里沿用历史前缀 `HM_`（环境变量）、库名 `hm_ticket`、容器名 `hm-ticket-*`，与「蛤蟆 / Hama」同源，此处保留不改 —— 改前缀会牵动 `.env`、compose 与 `common/config.py`，没有收益。

> **让 AI agent 接手改代码？先读 [AGENTS.md](AGENTS.md)** —— 里面是「改这里就会坏」的 10 条铁律、加 Agent / 加 API / 加技能的 SOP，以及本机踩过的环境坑。

---

## 1. 一分钟跑起来

两种形态，链路逻辑完全一样，只差中间件是不是真的：

### 形态 A：零依赖单机（最快，全部自动降级）

```powershell
# 1) 依赖（已在本机 conda 环境验过：python 3.11）
pip install -r deploy/requirements.txt

# 2) 环境变量
copy .env.example .env          # 里面有 LLM 网关地址与 key；留空则自动降级为规则兜底

# 3) 构建前端（产物由后端直接托管）
cd frontend; npm install; npm run build; cd ..

# 4) 起服务（8000 被占用时换 8010）
python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8010

# 5) 打开 http://127.0.0.1:8010/#/login ，用 cs01 / cs123456 登录
```

### 形态 B：真中间件 + 三容器（MySQL/Redis/Kafka/Neo4j/Milvus 全真）

```powershell
# 1) 起五个中间件（p1-local 覆盖文件只改宿主端口，不动默认编排）
docker compose -f deploy\docker-compose.yml -f deploy\docker-compose.p1-local.yml `
  up -d --wait mysql redis kafka neo4j milvus

# 2) 起三容器：backend(8000) / agent(8100) / web(8080)
docker compose -f deploy\docker-compose.yml -f deploy\docker-compose.p1-local.yml `
  up -d --wait backend agent web

# 3) 打开 http://127.0.0.1:8080/ ，账号同上
```

| 宿主端口 | 是谁 | 备注 |
|---|---|---|
| 8000 | backend 容器（业务 API） | 只写事件，不跑 Agent |
| 8100 | agent 容器（Agent 服务） | 消费 Kafka、跑 LangGraph |
| 8080 | web 容器（nginx） | 托管前端 + 反代 `/api` |
| 13306 / 16379 / 29092 / 7687 / 19530 | mysql / redis / kafka / neo4j / milvus | 16379 不是 6379：本机 6379 被别的项目的 Redis 占着 |

容器内跑真模型靠只读挂载，不烤进镜像：

```powershell
# deploy\.env 里设好宿主模型目录
HM_MODELS_DIR=C:/Users/28321/models     # 需含 bge-small-zh-v1.5/ 与 bge-reranker-v2-m3/
WITH_LOCAL_MODELS=1                     # 装 CPU 版 torch + sentence-transformers
# 路径不存在时不会启动失败，CE 按 cache-missing 自动降级为加权精排
```

演示账号：

| 账号 | 密码 | 角色 | 能做什么 |
|---|---|---|---|
| admin | admin123 | 管理员 | 全部功能 + 用户管理 |
| co01 | co123456 | 内容运营 | 本体/技能编辑、值班、派单规则、知识库 |
| cs01 / cs02 | cs123456 | 客服 | 建单、看 AI 卡、采纳/驳回（不能改技能） |
| dev01 | dev123456 | 产研 | 处理被派到自己的工单 |
| ops01 | ops123456 | 运维 | 值班表与运行观测 |

一条命令跑通端到端（建单 → 五 Agent → 卡片 → 采纳 → 派单）：

```powershell
python scripts/e2e_check.py --base http://127.0.0.1:8010
```

```
1) 健康检查与登录
  [PASS] 服务可用 · agent=True bus=memory
2) 创建工单（应立刻返回，不等 AI）
  [PASS] 建单返回 · 107ms          # 页面不等 AI
3) 等待后台 Agent 链路
  [PASS] AI 分析完成 · 70.5s       # classify → extract → recommend → talktrack
4) 一键采纳 → 自动派单
  [PASS] 已自动派单 · 内容运营-搜题组 / 内容运营 / 李内容
5) 总览与 Agent 状态
RESULT: ALL PASS
```

---

## 2. 架构

```
┌──────────────────────────── 前端（React + AntD，HashRouter）────────────────────────────┐
│ 处理总览大屏 │ 工单列表 │ 工单详情(AI 卡+采纳) │ 知识库 │ 知识图谱 │ 本体管理 │ 技能管理 │ 值班 │ 派单规则 │ 用户 │
└───────────────────────────────────────┬──────────────────────────────────────────────┘
                                        │ /api/*（Bearer JWT）
┌───────────────────────────────────────▼──────────────────────────────────────────────┐
│ 后端服务 FastAPI                                                                       │
│  auth/users/tickets/duty/routing/ai/ontology/skills/dashboard/knowledge                │
│  工单写库 + OperationLog + TicketEvent(outbox) ──┐                                     │
└─────────────────────────────────────────────────┼────────────────────────────────────┘
                                                  │ 与 binlog 同格式的事件（Kafka / 内存总线）
┌─────────────────────────────────────────────────▼────────────────────────────────────┐
│ 工单处理 Agent 服务（可独立容器）                                                      │
│  orchestrator：按 chain 决定链路（推荐链 / 闭环链），只投 topic，不直接调 Agent          │
│  classify ─► extract ─► recommend ─► talktrack ─► result ─► writeback                 │
│                  └─(closed)─► deposit / talktrack                                      │
│  Harness：模型选工具，框架控轮数/超时/降级；工具=向量检索/图谱查询/工单查询/技能加载/转人工 │
│  三路混合检索：业务文档 0.2 + 用户补充 0.5 + 历史经验 0.3 → rerank → 证据化方案           │
└─────────────────────────────────────────────────┬────────────────────────────────────┘
                                                  │ 唯一写回点
四存储：MySQL(业务) · Redis(幂等/缓存) · Milvus(向量) · Neo4j(本体图谱)
```

关键设计（都在代码里可指认）：

- **页面不等 AI**：`create_ticket` 只做「写库 + 事务内登记事件」，`OutboxDispatcher` 再把事件投进总线；AI 状态从 `queued → processing → done` 由 Agent 侧更新，前端详情页 4s 轮询。
- **Agent 之间不互相调用**：每个阶段只订阅自己的 topic、投下游 topic，独立 group、独立扩容（`agent_service/app/runtime.py` 的 `STAGE_TOPICS`）。
- **路由不赌模型**：链路选择是确定性状态机（`chain_plan`：closed → 闭环链，否则推荐链），模型只负责「读懂内容」的提取/推荐/话术。
- **唯一写回点**：所有结果都经 `writeback.apply_result` 落库，避免多 Agent 并发改同一张工单。
- **幂等**：事件 `ticket_no:event_type:version`；消费端 `stage:key`（Redis SETNX，无 Redis 退化为 `processed_events` 唯一约束）。
- **降级**：没有 LLM key/网络时，每个 Agent 都有 heuristic 兜底（同一个 Harness 接口），链路照常跑完并标注 `mode=heuristic`。

---

## 3. 与原文的功能对照

| 原文能力 | 复刻位置 |
|---|---|
| 工单变更产出 binlog 同格式事件、异步分析、结果回传 | `common/events.py`（`TicketEvent/BinlogMeta/routing_chain`）、`backend/app/services/event_outbox.py` |
| Kafka 双链路（待处理→推荐；已关单→判真解决→沉淀/话术） | `agent_service/app/runtime.py:chain_plan`、`Topics` 常量 |
| 五个 Agent + 1 个方案回流消费者 | `agent_service/app/agents.py`（ClassifyAgent/ExtractAgent/RecommendAgent/TalkTrackAgent/DepositAgent）+ `writeback.py` |
| LangGraph 编排 | `agent_service/app/graph.py`（`GRAPH_SPEC` 单一真相源 + `StateGraph` + 纯函数条件边 + `recursion_limit=20`）+ `runtime.py` 双模式（`HM_ORCHESTRATOR=langgraph|topic`，默认 langgraph）；`STAGE_TOPICS/chain_plan/next_stage` 全部由 spec 派生 |
| RAG 三路加权混合检索 + rerank + 证据化 | `agent_service/app/retrieval.py`（权重 0.2/0.5/0.3、`as_evidence`） |
| GraphRAG：6 实体 5 关系、以问题类别为枢纽、「出现于」直连业务线、多跳看跨业务线 Bug | `common/ontology.py`、`agent_service/app/graphrag.py`（`context_for/cross_line_problems/neighbors`）、前端 `Graph.jsx` |
| 本体管理增删改 + 全程审计 + 新类别自动发现 | `/api/ontology/*`、`graphrag.discover_problem`（classify 阶段调用） |
| Agent Harness + 渐进加载 Skill（先简介再正文）+ 发布即生效 | `agent_service/app/harness.py`、`skills.py`（TTL 缓存 + `invalidate()`）、`/api/skills/*` |
| 一键采纳 → 按分类命中角色映射 → 派给当班内容运营 → 写带方案摘要的操作日志 | `ticket_service.adopt_ai → auto_assign`（`meta.solution_summary`） |
| 数据飞轮：采纳/驳回偏好 → SFT + LoRA + DPO（宁可转人工） | `ml/export_dataset.py`、`ml/train_sft.py`、`ml/train_dpo.py` |
| 防泄漏切分、ShareGPT、混淆矩阵、三阶段评估 | `ml/export_dataset.py`（group/hash 切分）、`ml/evaluate.py`（结构合法 / 分类 F1 / 转人工安全） |
| vLLM + LiteLLM 一键切云端/本地、Langfuse 观测、Locust 压测 | `deploy/litellm-config.yaml`、`deploy/docker-compose.yml`（`--profile gpu/gateway`）、`deploy/locustfile.py` |
| 四存储 + 三容器分别部署 + 中间件 Compose 一键起 | `deploy/docker-compose.yml`（+ `deploy/docker-compose.p1-local.yml` 宿主端口覆盖）、`deploy/Dockerfile.backend|.web`、`deploy/nginx.conf`；**已本机实跑**：MySQL+Redis+Kafka+Neo4j+Milvus 全真、backend/agent/web 三容器 healthy，证据见 `docs/gap-closure-report.md` §8 |
| 页面：大屏 / 工单 / 图谱 / 本体 / 技能 / 值班 / 登录权限 | `frontend/src/pages/*`（11 个页面） |

---

## 4. 目录

```
common/            跨服务共享：配置、模型、事件契约、AI 契约、本体、LLM 客户端、鉴权
backend/app/       后端：api/routers（12 组）、services（工单/总线/outbox）、core（鉴权/Agent 桥）
agent_service/app/ Agent：runtime（编排）、agents（5+1）、harness、tools、retrieval、graphrag、vector_store、skills、writeback、idempotency
frontend/src/      React：pages（11）、api.js、App.jsx、styles.css
ml/                数据飞轮：export_dataset → train_sft → train_dpo → evaluate
deploy/            compose、Dockerfile、nginx、litellm、locust、requirements
scripts/           e2e_check（推荐链路）、e2e_closure（闭环链路）、fix_metrics（指标纠偏）、cleanup_demo（清残留）
tests/             pytest：smoke / agent_pipeline / api_extra / ml_pipeline / numbering / closure_api（18 项）
docs/              api-contract.md（前后端字段权威）、architecture.md、ml-flywheel.md
```

---

## 5. 接口与事件契约

字段名以 `docs/api-contract.md` 为唯一权威。常用：

```
POST /api/auth/login                 → {access_token, token_type, user}
GET  /api/tickets?status=&keyword=    → 分页列表（含 ai_* 结论）
POST /api/tickets                     → 建单（立即返回，ai_status=queued）
GET  /api/tickets/{no}                → 详情（ai 卡片：confidence/solution/evidence/talk_track）
POST /api/tickets/{no}/adopt          → 采纳并自动派单
POST /api/tickets/{no}/reject         → 驳回（写入偏好信号，喂 DPO）
POST /api/tickets/{no}/reanalyze      → 手工重跑
GET  /api/dashboard/overview|agents|recent
GET  /api/ontology/graph|insights|audits      POST/PATCH/DELETE entities|relations
GET  /api/skills     POST /{slug}/publish|rollback
GET  /api/knowledge/docs|search|stats
GET  /api/ai/runs|metrics|queue       POST /api/ai/feedback
GET  /api/agent/status  /healthz      POST /api/agent/trigger
```

事件（`common/events.py`）：

```json
{"schema_version":1,"event_id":"...","event_type":"ticket.updated",
 "occurred_at":"...","binlog":{"database":"hm_ticket","table":"tickets","pos":123},
 "before":{...},"after":{"ticket_no":"WO202611250005","status":"pending","version":2,...},
 "changed_fields":["content"],"idempotency_key":"WO202611250005:ticket.updated:2","trace_id":"..."}
```

---

## 6. 测试与验证

```powershell
python -m pytest -q                      # 39 passed：smoke 5 + agent 链路 4 + 接口 5 + 飞轮 2 + 编号 2 + 关单契约 1 + 回流形状 3 + 编排 spec 17
python scripts/e2e_check.py              # 真 LLM：建单→四段链路→卡片→采纳→派单
python scripts/e2e_closure.py            # 真 LLM：建单→关单带解决说明→判定→沉淀经验→回流
python scripts/check_retrieval.py        # 向量层区分度 / 精排层分布（hash vs bge / weighted vs CE）
python logs/probe_stack.py               # 五个中间件各取一份硬事实（MySQL/Redis/Kafka/Neo4j/Milvus）
python logs/container_status.py          # 三容器形态：warmup + vector + graph 镜像 + bus/idem
python -m locust -f deploy/locustfile.py --host http://127.0.0.1:8000 --headless -u 20 -r 5 -t 40s --only-summary
python logs/cleanup_loadtest.py --apply  # 压测后清场：只删标题带 #xxxx tag 的压测单（否则每张都会真跑一次 LLM）
python ml/export_dataset.py              # 从采纳/驳回样本导出 SFT + DPO
python ml/evaluate.py --mode heuristic   # 三阶段评估（结构/分类/转人工安全）
python ml/train_sft.py --dry-run         # 校验数据无同源泄漏
python ml/train_dpo.py --dry-run
```

实测记录（本机；形态 A = SQLite + 内存总线，形态 B = 五中间件全真 + 三容器）：

- 推荐链路：建单接口 ~100ms 返回；后台 45–75s 完成 `classify → extract → recommend → talktrack → writeback`，卡片写入业务线「拍照搜题」、问题「拍照闪退」、置信度 0.68→0.92、5 步方案、5 条证据、中文话术。
- 采纳后自动派单到「内容运营-搜题组 / 李内容」，操作日志依次 `create → ai_analyzed → assign → adopt`。
- 闭环链路：关单带「已指导升级到 5.4.0，复测十几次正常」→ `verdict=resolved`（已真正解决）→ `classify → deposit → writeback`，知识库 docs 15 → 16，新经验下一单即可被检索到。
- 形态 B 容器内：recommend 53.3s / 26391 tok，closure 13.5s / 4354 tok，Kafka `LAG 0`、Redis 8 个阶段幂等键、Neo4j 镜像 38/47、Milvus 14 行 dim 512。

### 联调中修掉的真问题（留作参考）

| 现象 | 根因 | 修法 |
|---|---|---|
| 大屏耗时 4 000 000 ms、run 耗时为负 | `AgentRun.created_at` 用本地时间、`finished_at` 用 UTC；进程被挂起时又量出跨小时耗时 | 统一 `_now()`；单步耗时按 `agent_timeout_seconds` 截断；`fix_metrics.py` 幂等纠偏历史数据 |
| 新工单一直 `queued`，AI 不动 | 工单号按「当日计数」生成，删单后重号，`processed_events` 里的旧幂等键把新事件当重复丢弃 | 序号改为 `SystemSetting` 持久计数器，首次按「工单表 + 幂等键」双水位初始化；`test_numbering.py` 兜住 |
| 关单后 AI 看不到解决说明 | 前端提交 `resolution_note`，但 `TicketPatch` 只声明了 `resolution`，pydantic 静默丢弃 | 两个键都接受；`test_ticket_closure_api.py` 兜住 |
| 偶尔整条回流丢失，库里 `ai_status` 停在 processing | 真实模型偶尔把话术再包一层（`talk_track: {segments:[...], talk_track:"..."}`），dict 直接写 TEXT 列触发 `sqlite3.ProgrammingError: type 'dict' is not supported` | 回流侧 `_text/_steps/_evidence` 形状归一 + Agent 侧提前压平；`test_writeback_shapes.py` 兜住 |
| 填了 `HM_KAFKA_BOOTSTRAP` 启动即 `AttributeError: 'KafkaBus' object has no attribute 'bind_loop'`；补上后消息仍无人消费 | `main.py:88` 调 `bind_loop` 但 `BaseBus` 未声明；`KafkaBus.subscribe()` 立刻起线程而 `_running=False` → 线程秒退 | `BaseBus.bind_loop` 默认空实现；`KafkaBus` 只登记订阅，消费线程延到 `start()`；`stats()` 补 `processed/failed/workers/topics` |
| 文档说「按 `HM_MILVUS_URI` 切 Milvus」，实际永远 `backend=memory` | `vector_store.py` 的 `self._milvus` 是从未赋值的死字段，零 Milvus 代码 | 实现 `MilvusVectorStore`（只存 id+vector，元数据回查关系库；签名变化全量重建；异常降级内存） |
| `graph.backend=neo4j` 且报 `entities=38 relations=47`，但 Neo4j 里 0 节点 0 关系 | ① `sync_mirror()` 全仓无人调用；② 关系 `MERGE` 用 `code:$a` 却传 `from_entity_id`（id≠code，边全丢）；③ `stats()` 拿账本数字冒充镜像规模 | 修 `sync_mirror`（id→code + 批量 MERGE）、加 `maybe_sync_mirror()` 签名懒同步、`stats()` 新增 `neo4j_mirror`（真去 Neo4j 数）与 `mirror_sync` |
| 压测 20 并发时 **3.27% 建单 500**：`Duplicate entry 'WO…117' for key 'tickets.ix_tickets_ticket_no'` | `next_ticket_no` 是读-改-写，两个事务都读到 116 各写 117；进程锁只保证串行、保证不了「未提交的值互相可见」（SQLite 无行锁） | 进程锁 + MySQL `SELECT … FOR UPDATE` + 无行锁方言的进程内高水位 `_SEQ_HIGH`；计数器首次建行用 SAVEPOINT；`create_ticket` 对撞号做 5 次有限重试；`test_numbering.py` 加 8 线程并发回归 |
| `/api/agent/status` 压测 p95 打满 3000 ms（转发超时） | agent 每次 status 都真去 Neo4j 数节点、去 Milvus 跑 `count(*)`（Strong 一致性约 400 ms） | `neo4j_counts(max_age=5)` 与 `MilvusVectorStore.stats(max_age=5)` 加 5 s TTL，规模变化主动失效；实测 p95 370 ms |
| 容器里 `orchestrator=langgraph / memory`，不是文档写的 sqlite | `No module named 'aiosqlite'` → `SqliteSaver` 静默降级 `MemorySaver`（重启即丢 checkpoint）；降级链本身是对的 | `aiosqlite==0.20.0` 进 `deploy/requirements.txt`，重建后实测 `langgraph / sqlite` |
| 知识库页显示 `chunks: 0` 但 Milvus 里有 16 条 | `MilvusVectorStore` 的 `_entries` 是「本进程检索缓存」，backend 从不检索所以恒空 | `chunks` 回落到 Milvus 实数，另给 `local_entries` 说明本地缓存条数 |

---

## 7. 降级与开关

| 变量 | 作用 |
|---|---|
| `HM_AGENT_EMBEDDED=true` | Agent 跑在后端进程内（本地开发）；`false` 则只发事件，由 agent 容器消费 |
| `HM_KAFKA_BOOTSTRAP` 空 | 用内存总线（单机）；填了走 Kafka，消费组不变 |
| `HM_REDIS_URL` 空 | 幂等退化到数据库唯一约束 |
| `HM_NEO4J_URI` 空 | 图存储用 SQLite 镜像（接口一致，`stats().backend` 会显示 sqlite） |
| `HM_MILVUS_URI` 空 | 向量检索用内存矩阵（hash embedding，确定性可复现） |
| `HM_LLM_API_KEY` 空 | 全部 Agent 走 heuristic 兜底，链路仍完整 |
| `HM_EMBEDDING_PROVIDER=hash` | 向量层用 md5 字符 n-gram（无语义但零依赖、可复现）；`sentence-transformers` 走本地 `bge-small-zh-v1.5`，模型缺失时自动回退 hash 并只 warn 一次 |
| `HM_RERANK_PROVIDER=local` | 精排用 CrossEncoder（`bge-reranker-v2-m3`，`0.65*CE + 0.35*加权`）；`weighted/off` 走原纯加权公式；模型缺失/超时/异常**整条回退加权**，`retrieve()` 不抛异常 |
| `HM_ORCHESTRATOR=langgraph` | 进程内 `StateGraph` 跑整条链（**不订阅阶段 topic → 不能按阶段跨容器扩容**）；`topic` 走旧逐站 publish，可 `compose scale agent=N` |
| `HM_LANGGRAPH_CHECKPOINT=memory` | `memory`=MemorySaver（重启丢 checkpoint 历史）；`sqlite`=AsyncSqliteSaver（`data/langgraph.db`，可跨重启查 thread） |
| `HM_LANGFUSE_ENABLED=false` | 关闭时 `tracing.py` 全链路 no-op：不 import langfuse、不连网、零开销；开启需 `PUBLIC_KEY/SECRET_KEY/HOST` |

---

## 8. 已知边界

- 图存储的 Neo4j 是**关系库账本的镜像**（`sync_mirror`，按实体/关系数签名懒同步），查询仍以账本为准；未做大规模图算法（PageRank 等）。
- 向量库默认 hash embedding；切 `sentence-transformers` 后实测相关/无关文本区分度从 +0.3032 提升到 +0.5003（`scripts/check_retrieval.py`）。
- 精排模型 `bge-reranker-v2-m3`（2.3 GB）在 hf-mirror 上 `hf_hub_download` 会卡死在 1 GiB，需用 `curl -C -` 断点续传到本地目录再把 `HM_RERANK_MODEL` 指向该目录。
- 容器内目前是 **CPU 推理**（embedding 预热 ~5 s、rerank ~1.5 s）；GPU 容器需要 NVIDIA Container Toolkit，未验证。
- `ml/train_*.py` 已真跑过 0.5B / 1.5B LoRA（`docs/gap-closure-report.md` §5），但 val 只有 5 条同业务线样本，只证明机制不证明泛化。
- 本机 `6379` 被另一个项目的 Redis 占用（WSL2 端口代理，不出现在 `Get-NetTCPConnection` 的 Listen 列表里），所以本项目 Redis 一律发布在 **16379**；误连会「看起来正常但写进别人的库」。
- Docker 构建若报 `failed to dial gRPC: header key "x-docker-expose-session-sharedkey" ...`，是 compose bake 的已知问题，`$env:COMPOSE_BAKE='false'` 后重试即可。
- `langgraph` 模式下 `status().bus.workers` 明显少于 `topic` 模式（只订阅 `hm.ticket.events` + `hm.agent.result`），这是模式差异不是故障。
