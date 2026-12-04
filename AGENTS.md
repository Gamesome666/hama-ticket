# AGENTS.md — 给接手这个仓库的 AI 编码 Agent

> 这是一份**操作手册**，不是介绍文档。人类向的说明在 `README.md`，设计取舍在 `docs/architecture.md`。
> 本文只写「你要改代码时必须知道、否则一定踩坑」的事实。所有条目都来自实际运行过的验证。

---

## 1. 这是什么

「hm-pad 学习机」的智能工单系统。核心是一条内循环：**有变更 → 异步分析 → 结果回传**。

三个可独立部署的部分：

| 层 | 目录 | 职责 |
|---|---|---|
| 后端业务 API | `backend/` | 工单 CRUD、采纳/派单、值班、路由、本体、技能、知识库、大屏 |
| Agent 服务 | `agent_service/` | 5 个 Agent + 1 个方案回流消费者，全部靠 Topic 接力 |
| 前端 | `frontend/` | React 18 + AntD 5 + Vite，11 个页面 |
| 共享契约 | `common/` | 表模型、事件、本体、LLM 客户端、AI 产出结构 —— **改这里等于同时改前后端** |

默认单机形态：SQLite + 内存总线 + 内存向量 + SQLite 镜像图 + 真 LLM。中间件全留空即可跑。

---

## 2. 30 秒跑起来

```powershell
$py = 'C:\Users\28321\anaconda3\envs\langchain_latest\python.exe'   # 本机唯一可用解释器（3.11）
cd <repo>

& $py -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8010 --log-level warning
```

- **必须用 8010**：本机 8000 被两个无关历史进程占着，别再试。
- 前端已构建进 `frontend/dist`，由后端直接托管（`HM_SERVE_FRONTEND=true`）。改前端后必须 `npm run build`，否则页面还是旧的。
- 打开 `http://127.0.0.1:8010/` → `admin/admin123`、`co01/co123456`（内容运营）、`cs01/cs123456`（客服）。
- 前端热更新另起：`cd frontend; npm run dev`（5273 端口，proxy 到后端）。

首次启动会跑种子（幂等）：6 用户 / 10 条路由 / 38 实体 / 47 关系 / 5 技能 / 13 篇知识 / 12 张工单。

---

## 3. 不改就会坏的铁律

### 3.1 状态变更必须走 service，不许在路由里直接赋值

任何工单字段写入都要经过 `backend/app/services/ticket_service.py` 的 `create_ticket` / `apply_update` / `adopt_ai` / `reanalyze`。它们负责：`version += 1`、写 `OperationLog`、`emit()` 登记事件（同一事务内的 outbox）。

绕过去写 `ticket.status = "closed"` 的后果：不发事件 → AI 不分析 → 闭环不沉淀 → 大屏统计错。

### 3.2 Agent 之间只发 Topic，绝不互相调用

`agent_service/app/runtime.py` 是唯一编排者。加/改一个阶段要同时改**三处**：

1. `STAGE_TOPICS`（topic + 消费组名）
2. `chain_plan()`（哪条链包含哪些阶段）
3. `next_stage()`（阶段推进顺序）

漏一处 → 链路静默断掉，`ai_status` 卡在 `processing`。

### 3.3 只有 `writeback` 能写工单 AI 字段

其余 Agent 只把结果塞进 `payload` 往下传。并发写同一工单的 AI 字段必然互相覆盖。

### 3.4 表列名有两处反直觉，别照直觉写

- 是 **`ai_need_human`**，不是 `ai_needs_human`（后者是 AI 产出里的 JSON 键名）。
- `AgentStep.output` / `Ticket.ai_solution` / `ai_evidence` 是 JSON 列，其余 `ai_*` 大多是 `String`/`Text`。

### 3.5 时间一律 `datetime.now()`

`common/models.py` 的默认值是 `datetime.now()`（naive 本地时间）。任何地方用 `datetime.utcnow()` 写 `finished_at` 都会让 `latency_ms` 变成 -8 小时的负数，并污染大屏 P95。`writeback.py` 里的 `_now()` 就是为此存在的。

### 3.6 幂等键的两个格式，不要自己发明

| 位置 | 格式 | 约束 |
|---|---|---|
| 事件 | `f"{ticket_no}:{event_type}:{version}"` | `TicketEvent.idempotency_key` 唯一 |
| 阶段 | `f"{stage}:{key}"` | `ProcessedEvent` **只有单列唯一**，不编 stage 会让 classify/recommend 互相顶掉 |

### 3.7 工单号只能走 `next_ticket_no()`

`common/ids.py` 用 `SystemSetting` 持久计数器（`ticket_seq:WO<yyyymmdd>`），首次按「工单表最大序号 + 幂等键里最大序号」双水位初始化。

**别改回「当日计数」**：删单后重号会让旧幂等键把新工单的 `ticket.created` 当重复事件丢掉，AI 永远不跑（这个 bug 真发生过，回归测试在 `tests/test_numbering.py`）。

### 3.8 写 TEXT 列之前先归一成字符串

模型偶尔把字段再包一层：`talk_track: {segments:[…], talk_track:"…"}`。直接把 dict 塞进 `ai_talk_track`（TEXT）会 `sqlite3.ProgrammingError: type 'dict' is not supported`，整条回流丢失、工单卡在 `processing`。

`writeback.py` 的 `_text()` / `_steps()` / `_evidence()` 就是形状归一器；新增 TEXT 字段时复用它。回归测试 `tests/test_writeback_shapes.py`。

### 3.9 本体关系 code 只有这 5 个

`APPEARS_IN`（出现于）/ `INVOLVES_MODULE`（涉及模块）/ `OCCURS_ON`（发生于）/ `VERSION_RELATED`（版本相关）/ `SOLVED_BY`（采纳方案）。

历史常量名（`APPLIES_TO_VERSION` / `REUSES_PATTERN`）**在库里不存在**，写了会静默建出孤儿边。

### 3.10 前端字段以契约为准

字段名看 `docs/api-contract.md`；展示用 `*_label` 字段（后端已翻译好中文），别在前端再维护一份映射表。

---

## 4. 常见任务 SOP

### 加一个 API
1. 逻辑写进 `backend/app/services/*.py`（不要写在路由里）
2. 路由加到 `backend/app/api/routers/<模块>.py`
3. 新模块要登记进 `backend/app/main.py` 的 `ROUTER_MODULES`
4. 补测试到 `tests/test_api_extra.py` 同类文件

### 加一个 Agent 阶段
1. `common/events.py`：`Topics` 加 topic
2. `common/ai_contract.py`：`AGENTS` / `AGENT_LABELS` 加名字（大屏与轨迹都读它）
3. `agent_service/app/agents.py`：子类 `BaseAgent`，**必须实现 heuristic 兜底**（`*_heuristic`），否则 LLM 挂掉时整链失败
4. `runtime.py` 三处（见 3.2）
5. `STAGE_TOPICS` 的消费组要独立，才能单独扩容

### 加一条技能（Skill）
管理页「新建 → 编辑 → 发布」即可热更新，代码不用动。技能按 `stage`（extract/recommend/talktrack/routing/closure）挂到对应 Agent，渐进加载：先给一句话简介，模型用 `load_skill` 工具取正文。

### 调 LLM
`common/llm.py` 是唯一入口：`chat()` / `chat_json()` / `embed()`。
- `HM_LLM_MODE=auto`：能连就用真模型，失败/超时自动降级到 heuristic（`mode` 字段会变 `heuristic`）
- 网关要求 `x-opencode-session` 头（任意非空），已在客户端内固定；**别删**
- `HM_EMBEDDING_PROVIDER=hash` 是确定性零依赖向量，换 `api` 或 `sentence-transformers` 才有真语义，但本地不必

### 改 Harness
`agent_service/app/harness.py`：模型决定调哪个工具，框架控轮数/超时/降级。工具清单在 `tools.py` 的 `build_tools()`（向量检索、图谱查询、工单查询、技能加载、读知识库、转人工）。加工具只加一个 `Tool(...)`，别改循环。

---

## 5. 改完必须验证

```powershell
$py = 'C:\Users\28321\anaconda3\envs\langchain_latest\python.exe'
& $py -m pytest -q                       # 21 项，改完必须全绿
& $py scripts\e2e_check.py --base http://127.0.0.1:8010 --timeout 240    # 真 LLM 推荐链路
& $py scripts\e2e_closure.py                                            # 真 LLM 闭环链路
docker compose -f deploy\docker-compose.yml config --quiet              # 编排静态校验（exit 0）
```

- 测试分 7 个文件：smoke / agent_pipeline / api_extra / ml_pipeline / numbering / ticket_closure_api / writeback_shapes。
- **改了 `common/models.py` 的表结构要删库重建**：`data/hm_ticket.db`（无迁移工具，`init_db()` 只 create）。
- 改了后端代码要**重启进程**才算数（无 reload）；日志在 `logs\server.log`。
- 联调残留清理：`$env:PYTHONPATH='.'; & $py scripts\cleanup_demo.py --apply`（否则 `ModuleNotFoundError: No module named 'common'`）。
- 大屏指标速查：`& $py scripts\probe_metrics.py`（一条命令看工单量/采纳率/各 Agent 平均耗时，`← 未测得耗时` 就是那种被历史数据拖成 0 的卡片）。
- 大屏指标被异常数据污染：`& $py scripts\fix_metrics.py`（幂等）。

---

## 6. 本机环境坑（踩过的，别重踩）

| 坑 | 表现 | 应对 |
|---|---|---|
| PowerShell 传多行 Python | `python -c "…"""…"` 被截断成 `SyntaxError: unterminated string literal` | 用 `write` 落临时 `.py` 再执行，或直接改文件 |
| 中文乱码 | `Set-Content` 默认编码 | 写文件用 `-Encoding UTF8`，或走编辑工具 |
| `logs\` 不存在 | `out-file : Could not find a part of the path …\logs\server.log` | 先 `New-Item -ItemType Directory logs` |
| agent-browser ref | `click @e8` → `Missing arguments for: click` | ref 加引号：`agent-browser click "@e8"`；截图要给**绝对路径** |
| 端口 8000 | 被两个历史 python 进程占用 | 统一用 8010 |
| Docker 引擎 | `docker ps` → `500 Internal Server Error …dockerDesktopLinuxEngine` | 引擎没起来时只做 `compose config` 校验，别指望起容器 |

---

## 7. 降级矩阵（不改代码，只改 `.env`）

| 留空/关掉 | 退化为什么 | 语义 |
|---|---|---|
| `HM_KAFKA_BOOTSTRAP` | 内存总线（消费组语义不变） | 一致 |
| `HM_REDIS_URL` | 幂等走 `processed_events` 唯一约束 | 一致，稍慢 |
| `HM_NEO4J_URI` | SQLite 镜像图（`stats().backend == "sqlite"`） | 一致，大图慢 |
| `HM_MILVUS_URI` | 内存向量矩阵 | 语义弱，接口一致 |
| LLM 不可用 | heuristic 兜底，`mode=heuristic` | 卡片仍完整，方案偏模板 |

容器形态只需 `HM_AGENT_EMBEDDED=false` + `HM_AGENT_API_URL=http://agent:8100`，链路逻辑不变。

---

## 8. 当前状态与已知边界

- 后端 / Agent / 前端 / ml / deploy / docs 均已实现，`pytest` 21 项通过，两条真 LLM 链路 ALL PASS。
- **Docker 只做过 `compose config` 校验**，没有真起过容器；本机验证全在 SQLite + 内存总线。
- **ml 训练只跑了 `--dry-run`**（校验无同源泄漏），没真拉 Qwen 微调。heuristic 基线：结构合法 100%、业务线/问题类别准确率 46.15%、问题类别宏 F1 0.3788、转人工 precision 0.857 / recall 0.75。
- 根目录的 `graph-check.png` / `phase1-detail.png` / `phase2-graph.png` 是调试截图，不属于代码。
- `agent_timeout_seconds`：config 默认 180s，当前 `.env` 覆盖为 **120s**（单个阶段的硬超时）。真实链路单阶段 10–37s、整条 run 70–125s；链路变慢时先看这个值和 `max_rounds`，别急着改 prompt。

---

## 9. 写代码的默认姿势

1. 先读 `docs/api-contract.md` 与对应 `service`，别先写路由。
2. 新逻辑优先进 service / Agent，路由与页面保持薄。
3. 动了 `common/` 就当**破坏性变更**处理：同时检查后端、Agent、前端三处引用。
4. 每加一条业务规则，顺手加一条测试 —— 现有 4 个真 bug 全部靠回归测试兜住，没有一条是靠肉眼发现的。
