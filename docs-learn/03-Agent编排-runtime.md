# 03-Agent 编排：一份 GRAPH_SPEC 驱动两种执行模式

> 工单写库之后，那条「5 个 Agent 接力」的链路由谁决定、怎么跑、结果怎么落回工单。
> 对应源码：`agent_service/app/graph.py`（213 行）、`runtime.py`（737 行）、`writeback.py`（231 行）、`idempotency.py`（115 行）、`tracing.py`（220 行）。

## 0. 这一册要解决的问题

想象一条流水线：工单刚被客服录进来，先有一个 Agent 判断「这是什么问题」，再有一个把设备型号、版本、报错码抠出来，第三个去知识库和本体里翻证据写方案，第四个把方案翻译成客服能直接复制的话术，最后一个把四份产出收拢、一次性写回工单。

问题来了——**这五个谁先谁后，由谁说了算？**

最省事的写法是让大模型自己决定「下一步调哪个」。这条路走不通：模型今天说下一步是 extract，明天说下一步是 recommend，同一张工单跑两遍结果不一样，线上出问题你连复现都做不到。这个项目的选择是——**顺序交给一份写死的表，模型只负责「读懂内容」，不负责「决定流程」**（`agent_service/app/runtime.py:4-5`）。

第二个问题：这张表要不要写两遍？因为这个系统有**两种跑法**：一种是在一个进程里把整条链一口气跑完（LangGraph `StateGraph`），另一种是每个阶段订阅自己的 topic、逐站往下投（跨容器按阶段扩容）。如果两种跑法各维护一份阶段顺序，早晚会漂移成两份不一样的东西。项目的答案是**一份 `GRAPH_SPEC`，两种执行模式都从它派生**（`agent_service/app/graph.py:14-19`）。

第三个问题最阴：链路断了，页面不报错、日志没有 traceback，工单安安静静卡在 `processing`。这一册要让你有能力在 5 分钟内定位这类"静默断链"。

## 1. 核心概念表

| 术语 | 一句话解释 | 代码位置 |
|---|---|---|
| `GRAPH_SPEC` | 编排的唯一真相源：节点、边、三条链路、一个条件分支表 | `agent_service/app/graph.py:39` |
| `nodes` | 6 个节点的名字/类型/topic/消费组；5 个 `agent` + 1 个 `writeback` | `graph.py:46-53` |
| `edges` | 固定边（无条件跳转），4 条 | `graph.py:55-60` |
| `chains` | 三条链路的**线性阶段列表**（不含回流） | `graph.py:62-66` |
| `branches` | `classify` 之后的条件边表，键是链路 key，值是下一节点名 | `graph.py:68-74` |
| `stage_topics()` | 从 spec 派生 `{stage: (topic, group)}` | `graph.py:90-96` |
| `chain_key()` | 把 `recommend`/`closure` + verdict 归一成三个链路 key 之一 | `graph.py:106-117` |
| `chain_plan()` | 返回整条链的阶段序列，末尾补 `result` | `graph.py:120-127` |
| `next_stage()` | 给定当前阶段，返回下一站；不在 plan 里返回 `None` | `graph.py:130-136` |
| `route_after_classify()` | 图的条件边函数，只读 `chain`/`verdict` | `graph.py:162-165` |
| `RECURSION_LIMIT` | 图的最大步数 20，防条件边写错时死循环 | `graph.py:31` |
| `RESULT_STAGE` | 回流阶段在 plan 里的名字，值是字符串 `"result"` | `graph.py:34` |
| `STAGE_TOPICS` | 运行时用的阶段表，**由 `stage_topics()` 派生，不是手写常量** | `runtime.py:57` |
| `HM_ORCHESTRATOR` | 执行模式开关：`langgraph`（默认）/`topic` | `runtime.py:53-54` |
| 信封（envelope） | 阶段之间传的消息体：`trace_id`/`run_id`/`stage`/`payload` 等 | `runtime.py:304-315` |
| `payload` | 阶段产出累计容器（`classification`/`extraction`/`recommendation`/`talktrack`/`verdict`/`tokens`/`latency_ms`） | `runtime.py:287-295` |
| `AgentRun` | 一次完整分析（一条链跑一遍），记 `steps_count`/`latency_ms`/`status` | `common/models.py:361` |
| `AgentStep` | 一次阶段执行，`output` 是 JSON 列 | `common/models.py:380` |
| `ai_status` | 工单上的 AI 状态：`none/queued/processing/done/failed` | `common/models.py:133` |
| `ProcessedEvent` | 幂等账本，`idempotency_key` **单列唯一** | `common/models.py:198-207` |
| DLQ | 死信 topic `hm.agent.dlq`，静默断链的现场唯一证据 | `common/events.py:34` |
| `apply_result()` | 唯一写回点，写 16 个 `ai_*` 列 | `writeback.py:83` |
| `_text()`/`_steps()`/`_evidence()` | 三个形状归一器，防模型"抽风"塞 dict 进 TEXT 列 | `writeback.py:33/58/74` |
| `_NullSpan` | 没接 tracing 时的同形空对象，业务代码不用写 `if` | `tracing.py:40-52` |

## 2. 代码走读

按**实际调用顺序**走：进程启动怎么装配 → 事件进来怎么分流 → 一个阶段怎么跑 → 图怎么把阶段串起来 → 结果怎么写回。文件顺序在这里不管用。

### 2.1 装配期：`STAGE_TOPICS` 是派生的，不是手写的

`runtime.py:57` 只有一行：

```python
STAGE_TOPICS: Dict[str, Tuple[str, str]] = stage_topics()   # 从 GRAPH_SPEC 派生
RESULT_TOPIC, RESULT_GROUP = result_topic()
```

这一行是整个模块的设计支点。改造之前 `STAGE_TOPICS` 是手写常量，和 `chain_plan()`、`next_stage()` 三处并列；现在它从 `graph.py:90-96` 的 `stage_topics()` 算出来，而 `stage_topics()` 的输入只有 `GRAPH_SPEC["nodes"]` 里 `kind == "agent"` 的那 5 条。

后果分两头：

- **好的一面**：加一个阶段只改 `graph.py:46` 加一行 dict，topic 与消费组自动出现在 `STAGE_TOPICS`、`_stats`（`runtime.py:122-134`）、图节点（`runtime.py:492-497`）、`status()` 报表（`runtime.py:676-693`）里。
- **危险的一面**：`STAGE_TOPICS` 变短了，`next_stage()` 也一起变短，两处一起错，**没有任何一处会抛异常**。

### 2.2 `GRAPH_SPEC` 的四个键，各管一段

`graph.py:39-75` 是一份纯数据。拆开看：

```python
"nodes": [
    {"name": "classify", "kind": "agent", "topic": Topics.CLASSIFY, "group": "hm-classify"},
    ...
    {"name": "writeback", "kind": "writeback", "topic": Topics.RESULT, "group": "hm-writeback"},
],
"edges": [("extract","recommend"), ("recommend","talktrack"), ("talktrack","writeback"), ("deposit","writeback")],
"chains": {
    "recommend": ["classify","extract","recommend","talktrack"],
    "closure_resolved": ["classify","deposit"],
    "closure_unresolved": ["classify","talktrack"],
},
"branches": {"classify": {"recommend":"extract","closure_resolved":"deposit","closure_unresolved":"talktrack"}},
```

四个键各自被不同的消费方读：

| 键 | 谁读 | 用途 |
|---|---|---|
| `nodes` | `stage_topics()`（`graph.py:90`）、`node_names()`（`graph.py:81`）、`build_graph()`（`graph.py:200`） | 生成订阅表 + 图节点 |
| `edges` | `build_graph()`（`graph.py:210-211`） | 图里加固定边 |
| `chains` | `chain_plan()`（`graph.py:127`） | topic 模式的逐站推进顺序 |
| `branches` | `route_after_classify()`（`graph.py:165`）、`build_graph()`（`graph.py:204-209`） | 图里的条件边 |

注意 `nodes` 里的 `writeback` 的 `kind` 是 `"writeback"` 而不是 `"agent"`——这一个字段决定了它会不会出现在 `stage_topics()` 里（`graph.py:95` 用 `node["kind"] == "agent"` 过滤）。写回不是"一个阶段"，它是链的终点，不该有独立订阅。

### 2.3 三个派生函数：`stage_topics` / `chain_plan` / `next_stage`

**`stage_topics()`**（`graph.py:90-96`）—— 字典推导，5 条。

**`chain_key()`**（`graph.py:106-117`）—— 这里有个防守动作值得单独说。它的入参叫 `verdict`，但注释明说"调用方很容易顺手把 payload 直接塞进来"：

```python
if chain == "closure":
    v: Dict[str, Any] = verdict or {}
    if isinstance(v.get("verdict"), dict):   # 传进来的是 payload，不是 verdict 本体
        v = v["verdict"]
    return "closure_resolved" if v.get("resolved") else "closure_unresolved"
return "recommend"
```

为什么要防？因为「未解决却走了沉淀」这种错比抛异常难查得多——`deposit` 会老老实实把一张没解决的工单写成"历史经验"，下一条类似的工单就会被这条错经验污染。传错参数不报错，只是语义反了，所以宁可在函数里多一层 `isinstance` 探测。

还要注意 `resolved=None` 的落点：`judge_closure()`（`agent_service/app/agents.py:587`）在结案描述里既没解决信号也没未解决信号时返回 `{"resolved": None}`，`v.get("resolved")` 是假值，于是走 `closure_unresolved`。这个方向是对的——判不准就当没解决，别沉淀。

**`chain_plan()`**（`graph.py:120-127`）—— 一行核心：

```python
key = chain_key(chain, (payload or {}).get("verdict") or {})
return list(GRAPH_SPEC["chains"][key]) + [RESULT_STAGE]
```

末尾那个 `+ [RESULT_STAGE]` 是关键：`chains` 里存的是"不含回流"的阶段，回流统一补在尾部，所以 `status()` 报出来的三条链（`runtime.py:708-712`）都带 `result` 收尾。

**`next_stage()`**（`graph.py:130-136`）—— 查表推进：

```python
idx = plan.index(stage)
except ValueError:
    return None                       # 阶段不在 plan 里
return plan[idx + 1] if idx + 1 < len(plan) else None   # 已是最后一站
```

这两种 `None` 在 topic 模式下并入同一条路：`runtime.py:349-352` 拿到 `None` 就投 DLQ 然后 `return`，**不推进、不改工单状态**。

### 2.4 `route_after_classify()`：为什么必须是纯函数

`graph.py:162-165`：

```python
def route_after_classify(state: GraphState) -> str:
    """分类之后的分支（确定性纯函数：只读 chain / verdict，绝不碰 payload）。"""
    key = chain_key(state.get("chain") or "recommend", state.get("verdict") or {})
    return GRAPH_SPEC["branches"]["classify"][key]
```

LangGraph 的条件边函数会被多次调用（重放、checkpoint 恢复、`recursion_limit` 内的重入）。它一旦有副作用——读数据库、调模型、改 payload——同一个 state 重放两次就会得到两个不同的下一站，这条链就不可复现了。

所以这里刻意只读两个字段，而这两个字段在 `_run_graph()` 建 state 时就已经拍平到顶层（`runtime.py:554`：`"verdict": dict(payload.get("verdict") or {})`）。把 verdict 从 `payload` 提到 state 顶层，就是为了让条件边不用深挖 `state["payload"]["verdict"]` ——少一层解引用，就少一次"payload 结构变了条件边跟着崩"的机会。

### 2.5 `build_graph()`：spec 翻译成 StateGraph

`graph.py:182-213`。三步：

```python
missing = [name for name in node_names() if name not in nodes]
if missing:
    raise KeyError(f"节点实现缺失：{missing}")      # 图节点和实现对不上，立刻炸
```

这个检查是**唯一会主动报错的地方**。谁加了 `GRAPH_SPEC["nodes"]` 却没在 `runtime._graph_nodes()`（`runtime.py:492-497`）里给实现，编译期就 `KeyError`，不会拖到运行时。

```python
graph.add_edge(START, GRAPH_SPEC["entry"])                        # START → classify
graph.add_conditional_edges(
    GRAPH_SPEC["entry"], route_after_classify,
    {target: target for target in sorted(set(branch.values()))},   # extract/deposit/talktrack
)
for src, dst in GRAPH_SPEC["edges"]:
    graph.add_edge(src, dst)
graph.add_edge(GRAPH_SPEC["terminal"], END)                       # writeback → END
```

`{target: target ...}` 这个写法是把"返回值 → 节点名"做成恒等映射，因为 `route_after_classify` 直接返回节点名。`sorted(set(...))` 只是为了让编译出的图稳定（同一份 spec 每次编译出同样的结构，便于对比 checkpoint）。

`RECURSION_LIMIT = 20`（`graph.py:31`）传在哪？不在 `build_graph` 里，在 `_run_graph()` 的 config（`runtime.py:560`）。注释写"阶段数 5 + 回流 1，留足余量"——20 步对一条 5 节点的链是 4 倍冗余，条件边写错成环时会在第 20 步被 LangGraph 掐断，抛 `GraphRecursionError`，被 `runtime.py:567-571` 兜住记 DLQ，而不是把进程转死。

### 2.6 `start()`：两种模式订阅的东西不一样

`runtime.py:188-209`：

```python
bus.subscribe(Topics.EVENTS, self.handle_event, group="hm-orchestrator")
if self.orchestrator == "topic":
    for stage, (topic, group) in STAGE_TOPICS.items():
        bus.subscribe(topic, self._stage_handler(stage), group=group)
else:
    log.info("langgraph 模式：阶段 topic 不订阅，链路在进程内由 StateGraph 执行")
bus.subscribe(Topics.RESULT, self.handle_result, group=RESULT_GROUP)
```

这是双模式最容易踩坏的一处：langgraph 模式下**坚决不订阅阶段 topic**（`runtime.py:197-200`）。如果订阅了，同一个阶段会被执行两次——一次是图节点直接调 `_execute_stage`，一次是消费者收到自己（或别人）投的消息再调一次。第二次会被阶段级幂等挡掉（`runtime.py:372-374` 返回 `False`），但它会**继续推进链路**（`runtime.py:349-353`），于是下游阶段跑两遍。

`Topics.RESULT` 在两种模式下都订阅（`runtime.py:201`）：langgraph 模式下外部仍可以直接往 `hm.agent.result` 投一条结果（联调、补数），消费者是同一个 `handle_result`。

### 2.7 `handle_event()`：入口，四件事

`runtime.py:248-325`。这段是全链路的闸门，按顺序拆：

**① 取键**（`runtime.py:249-257`）

```python
after = message.get("after") or {}
ticket_no = after.get("ticket_no") or message.get("ticket_no") or ""
key = message.get("idempotency_key") or f"{ticket_no}:{event_type}"
```

正常路径下 `idempotency_key` 由后端给，形如 `{ticket_no}:{ticket_type}:{version}`（`AGENTS.md` §3.6）。`or` 后面的兜底键**没有 version**——两条同类型事件会撞成同一个键，第二条被当重复丢掉。这条兜底只在消息缺字段时生效，属于"能跑但会漏事件"的降级。

**② 幂等 acquire**（`runtime.py:261-264`）

```python
if not self.idempotency.acquire(f"event:{key}", stage="orchestrator", db=db):
    self.duplicates += 1
    return
```

注意 `stage="orchestrator"` 这个命名空间——事件级和阶段级共用一张 `processed_events` 表，靠 `stage` 前缀区分（落库键是 `orchestrator:event:...`，见 `idempotency.py:68`）。

**③ 分流 + 建 run**（`runtime.py:273-285`）

```python
chain = "closure" if ticket.status == "closed" else "recommend"
run = AgentRun(trace_id=trace_id, ticket_id=ticket.id, ticket_no=ticket.ticket_no,
               event_type=event_type, chain=chain, status="running", current_agent="classify")
db.add(run); db.flush(); run_id = run.id
```

`chain` 只看 `ticket.status`——已关单走闭环判定，其余走方案推荐。这里没有第三种情况，也没有"已关单但想重跑推荐"的开关：想重跑只能走 `trigger()`（`runtime.py:655-671`），它自己造一个新 `idempotency_key`（`runtime.py:667`）。

**④ 组 payload、改工单状态**（`runtime.py:287-299`）

```python
payload = {"snapshot": _snapshot(ticket), "event_type": event_type, "event_id": ...,
           "changed_fields": ..., "chain": chain, "tokens": 0, "latency_ms": 0}
if chain == "closure":
    payload["verdict"] = judge_closure(db, payload["snapshot"])   # 同事务内判定
ticket.ai_status = "processing"
ticket.ai_trace_id = trace_id
```

`ai_status="processing"` 在这一行落库。**这一行就是"卡 processing"这个故障的坐标**：之后任何一条不推进、不写回、也不改状态的路径，工单都会永远停在这个值上。

`judge_closure` 在同一个事务里跑完（`runtime.py:297`），所以 `payload["verdict"]` 在链开始前就存在——条件边不需要"边跑边问模型判没判完"。

**⑤ 分发**（`runtime.py:301-320`）

```python
first = chain_plan(chain, payload)[0]          # 恒为 "classify"
log.info("事件入队 %s(%s) 链路=%s 首站=%s 编排=%s", ticket_no, event_type, chain, first, self.orchestrator)
envelope = {"schema_version": 1, "trace_id": ..., "run_id": run_id, "stage": first, ...}
if self.orchestrator == "langgraph":
    await self._run_graph(envelope)
else:
    await self._dispatch(envelope, first)
```

`first` 永远是 `classify`，因为三条 chain 的首元素都是它（`graph.py:63-65`）。这行日志长得和实跑日志一模一样：

```
15:35:29  事件入队 WO202611270431(ticket.created) 链路=recommend 首站=classify 编排=langgraph
```

对应 `runtime.py:303`。看到"编排=langgraph"就知道后面不会有阶段 topic 的消费日志，五个阶段的执行证据只在 `AgentStep` 表和图节点里。

### 2.8 `_execute_stage()`：两种模式共用的唯一阶段执行体

`runtime.py:355-445`。这是整册最该背下来的一段——**langgraph 的图节点和 topic 的消费者都调它**（`runtime.py:342` 与 `runtime.py:471`），所以两种模式的幂等、落库、计数语义完全一致。

```python
key = f"{message.get('idempotency_key')}:{stage}"     # 阶段键：事件键 + 阶段名
started = time.perf_counter()
with session_scope() as db:
    if not self.idempotency.acquire(key, stage=stage, db=db):
        self.duplicates += 1
        return payload, False                          # 幂等命中，什么都不做
    ctx = AgentContext(db=db, snapshot=payload.get("snapshot") or {}, run_id=run_id, ...)
    agent = get_agent(stage)
    output = await agent.run(ctx)
    elapsed = int((time.perf_counter() - started) * 1000)
    elapsed = max(0, min(elapsed, int(self.settings.agent_timeout_seconds * 1000)))
```

三个设计点：

**幂等在 Agent 之前**（`runtime.py:372`）。acquire 失败直接返回，`agent.run` 一次都不调。重复消息不花 token，这是最省钱的顺序。

**`elapsed` 被夹了一道**（`runtime.py:385-387`）。`perf_counter` 量的是墙钟，进程被 OS 挂起（笔记本合盖、容器被 cgroup 冻结）、或者网络栈卡在重传上，会量出 30 分钟这种数字。这个值会进 `AgentStep.latency_ms`（`runtime.py:420`）、`payload["latency_ms"]`（`runtime.py:404`）、`AgentRun.latency_ms`（`writeback.py:185`）和大屏的平均耗时（`runtime.py:689`）。一个 30 分钟样本能把整张卡的 P95 拉到没法看，所以上界取 `agent_timeout_seconds * 1000`——单阶段的物理上限就是超时时间，超过它的样本一定是测量噪声，不是真实耗时。

**产出按阶段名分槽**（`runtime.py:389-401`）：

```python
if stage == "classify":   payload["classification"] = data
elif stage == "extract":  payload["extraction"] = data
elif stage == "recommend": payload["recommendation"] = data; payload["retrieval"] = payload.get("retrieval") or {}
elif stage == "talktrack": payload["talktrack"] = data
elif stage == "deposit":  payload["deposit"] = data
```

这是 `writeback.apply_result()` 那 16 个字段的**唯一数据来源**。这五个键名一旦改动，写回层读不到就静默写空——`payload.get("recommendation") or {}`（`writeback.py:93`）不会报错，只会给工单写一张空卡片。

累加与落库（`runtime.py:403-428`）：

```python
payload["tokens"] = int(payload.get("tokens") or 0) + int(output.tokens or 0)
payload["latency_ms"] = int(payload.get("latency_ms") or 0) + elapsed
db.add(AgentStep(run_id=run_id, agent=stage, status=output.status,
                 input_summary=ctx.text[:400],
                 output={"data": data, "mode": output.mode, "confidence": output.confidence, "trace": output.trace},
                 model=(output.trace or {}).get("model") or "",
                 tokens=int(output.tokens or 0), latency_ms=elapsed, error=output.error or ""))
run.current_agent = stage
run.steps_count = int(run.steps_count or 0) + 1
run.tokens = int(run.tokens or 0) + int(output.tokens or 0)
```

`input_summary` 截 400 字（`runtime.py:411`），因为是 TEXT 列又要在轨迹页展示——完整 prompt 会把列表页拖死。`output` 里存三样东西：归一过的 `data`、`mode`（`llm`/`heuristic`/`deterministic`）、`confidence`，这样前端不用回头再算。

失败路径（`runtime.py:438-445`）：`self.failed += 1`、`stat["failed"] += 1`、`_mark_failure()` 把工单改成 `ai_status="failed"` 并写一句人话摘要（`runtime.py:619-635`），最后抛 `StageFailed`。**DLQ 不在这里投**——注释写得很清楚（`runtime.py:360`），让调用方决定，避免同一个失败投两次。

### 2.9 图模式：节点怎么包装、终点为什么不 publish

**节点工厂**（`runtime.py:465-481`）：

```python
async def _node(state: GraphState) -> Dict[str, Any]:
    message = self._stage_message(state, stage)        # state → 与 topic 模式同构的信封
    try:
        payload, _executed = await self._execute_stage(stage, message)
    except StageFailed as exc:
        await self._to_dlq({**message, "stage": stage}, exc.reason)
        raise _GraphAbort(stage) from exc
    return {"stage": stage, "payload": payload, "steps": list(state.get("steps") or []) + [stage]}
```

`_stage_message()`（`runtime.py:450-463`）把 `GraphState` 还原成信封，字段和 `handle_event` 组出来的那份**逐字段对齐**。这是"两条路径共用一套落库逻辑"能成立的前提——`_execute_stage` 只认信封，不认 state。

`raise _GraphAbort` 是故意让图炸：LangGraph 的 `ainvoke` 只有节点抛异常才会中止。但如果直接抛原异常，`_run_graph` 的兜底（`runtime.py:567-571`）会再投一次 DLQ。所以这里抛一个专用异常（`runtime.py:84-90`），由 `_run_graph` 单独 catch 掉当"正常中止"处理（`runtime.py:565-566`），只记一行 info。

**终点节点**（`runtime.py:483-490`）只有 6 行：

```python
async def _graph_writeback_node(self, state: GraphState) -> Dict[str, Any]:
    """图的终点：复用唯一写回点 handle_result（不 publish，避免双重写回）。"""
    message = self._stage_message(state, RESULT_STAGE)
    await self.handle_result(message)
    return {"stage": RESULT_STAGE, "steps": list(state.get("steps") or []) + ["writeback"]}
```

它调的是 `handle_result`（也就是 topic 模式下 `Topics.RESULT` 的消费者，`runtime.py:576-587`），**直接调，不 publish**。

为什么不 publish？如果这里投一条 `Topics.RESULT` 消息，这个进程自己订阅着 `Topics.RESULT`（`runtime.py:201`），同一条结果会被 `handle_result` 处理两遍。`apply_result` 没有幂等保护（`writeback.py:83-197` 没有任何 acquire），第二遍会再写一次 `OperationLog(action="ai_analyzed")`、再 `run.steps_count += 1`（`writeback.py:187`）——工单的时间线上出现两条"AI 完成分析"，`runs` 表的 `steps_count` 变成 6。

### 2.10 `_run_graph()`：怎么把整条链跑起来

`runtime.py:542-571`：

```python
state: GraphState = {"trace_id": ..., "run_id": ..., "ticket_id": ..., "ticket_no": ...,
                     "chain": ..., "idempotency_key": ..., "attempt": ...,
                     "payload": payload, "verdict": dict(payload.get("verdict") or {}), "steps": []}
config = {"configurable": {"thread_id": f"{state['ticket_no']}:{state['trace_id']}"},
          "recursion_limit": RECURSION_LIMIT}
app = await self._ensure_graph()
await app.ainvoke(state, config=config)
```

`thread_id` 拼了 `ticket_no` 和 `trace_id` 两段（`runtime.py:559`）。只用 `ticket_no` 会让同一张工单的第二次分析接着上一次的 checkpoint 跑；加上 `trace_id`（每次分析新生成，`runtime.py:253`）就天然隔离了。

`_ensure_graph()`（`runtime.py:521-540`）是双检锁惰性编译：同进程只编译一次，`_sqlite_conn` 在 `stop()` 里关（`runtime.py:235-241`）。

**checkpoint 的降级链**（`runtime.py:499-519`）：`HM_LANGGRAPH_CHECKPOINT=sqlite` 时尝试 `AsyncSqliteSaver`，`import aiosqlite` / `from langgraph.checkpoint.sqlite.aio import ...` 任何一步炸掉，就记一行 warning、把 `_checkpoint_kind` 设成 `memory`、返回 `None`，由 `_ensure_graph()` 退回 `MemorySaver()`（`runtime.py:532-537`）。实跑日志就是这条：

```
15:35:29  WARNING  SqliteSaver 不可用，自动降级 MemorySaver：No module named 'langgraph.checkpoint.sqlite'
15:35:29  StateGraph 编译完成：checkpoint=memory recursion_limit=20
```

对应 `runtime.py:517` 和 `runtime.py:539`。**checkpoint 降级不影响链路正确性**：MemorySaver 只是把状态放内存，进程重启后丢 checkpoint，但每张工单的结果早已写进库。`status()` 里 `orchestrator_checkpoint` 报的是"配置意图"而不是实际类型（`runtime.py:164-171`），就是为了图还没编译时也能如实回答。

### 2.11 `handle_stage()` 与 `handle_result()`：topic 模式的两个消费者

**`handle_stage()`**（`runtime.py:336-353`）只有 3 个动作：

```python
payload, executed = await self._execute_stage(stage, message)
if not executed:
    return                                    # 幂等命中：不推进链路
nxt = next_stage(message.get("chain") or "recommend", stage, payload)
if nxt is None:
    await self._to_dlq({**message, "stage": stage}, f"stage {stage} 无后继")
    return
await self._dispatch({**message, "stage": nxt, "payload": payload}, nxt)
```

这里和 langgraph 节点有一处**行为不对称**：幂等命中时 topic 模式 `return`（链路停在这里），图模式照旧返回 payload 让图继续走下一站（`runtime.py:471-479` 没看 `_executed`）。实际影响有限——事件级幂等已经在入口挡掉了重复（`runtime.py:261`），能走到阶段级重复的场景是"同一条 trace 被重放"，此时图继续跑反而是对的（重放要的是完整结果）。

**`handle_result()`**（`runtime.py:576-587`）：

```python
payload = dict(message.get("payload") or {})
payload.setdefault("ticket_no", message.get("ticket_no") or "")
payload.setdefault("trace_id", message.get("trace_id") or "")
payload.setdefault("run_id", message.get("run_id"))
payload.setdefault("chain", message.get("chain"))
await self.writeback.handle({**message, "payload": payload})
stat["processed"] += 1
```

前四行是补路由信息：topic 消息的信封上有 `ticket_no`，`payload` 里没有，而 `apply_result` 只认 `payload["ticket_no"]`（`writeback.py:85`）。`setdefault` 而不是赋值——payload 里已有的值优先。

一个坑：`stat["processed"] += 1` 在 try 之外，`writeback.handle` 内部把异常吞了（`writeback.py:224-226` 只 `self.failed += 1`）。所以**回流失败时 `status()["agents"]` 里 `result` 这一项仍然记一次 processed**，真失败数只在 `writeback.failed` 里（`runtime.py:726`）。

### 2.12 `writeback.apply_result()`：唯一写回点

`writeback.py:83-197`。这是全项目唯一允许改工单 `ai_*` 字段的地方（`AGENTS.md` §3.3）。写 16 个字段，按来源分组：

| 字段 | 来源 | 行号 |
|---|---|---|
| `ai_status="done"` | 固定值 | `writeback.py:97` |
| `ai_business_line` / `ai_problem_type` | `classification`，带旧值兜底 | `98-99` |
| `ai_confidence` | `recommendation.confidence` → `classification.confidence` → 0.0 | `100` |
| `ai_need_human` | 三处 or：`classification` / `recommendation` / `verdict.resolved is False` | `101-103` |
| `ai_summary` | `_text(recommendation.summary)` | `104` |
| `ai_solution` | `_steps(recommendation.steps or .solution)` | `105` |
| `ai_evidence` | `_evidence(recommendation.evidence)` | `106` |
| `ai_talk_track` | `_text(talktrack.talk_track)` | `107` |
| `ai_verdict` | `verdict.resolved` 非 None 时写 `resolved`/`unresolved` | `108-110` |
| `ai_trace_id` / `ai_chain` | payload，带旧值兜底 | `111-112` |
| `ai_model` | 取值链有缺陷，见 5.1 | `113-118` |
| `ai_tokens` / `ai_latency_ms` | payload 累加值 | `119-120` |
| `ai_updated_at` | `_now()` | `121` |

三个形状归一器对应三种"模型抽风"，都是同一个后果链：**dict 塞进 TEXT 列 → `sqlite3.ProgrammingError: type 'dict' is not supported` → 整条回流丢失 → 工单卡 `processing`**（`writeback.py:36-38` 的注释原话）。

**`_text()`**（`writeback.py:33-55`）—— 模型把字段再包一层。现场就是 `talk_track: {segments:[...], talk_track:"..."}`。它的策略是**按优先级找可读键**：

```python
_TEXT_KEYS = ("talk_track", "text", "content", "summary", "answer", "value")
if isinstance(value, dict):
    for key in _TEXT_KEYS:
        if key in value:
            got = _text(value[key])        # 递归，防再包一层
            if got:
                return got
    segments = value.get("segments")
    if isinstance(segments, list):
        return "\n\n".join(part for part in (_text(s) for s in segments) if part)
    return ""                              # 都不命中：写空串，绝不写 repr
```

两个细节值得抄：**递归调用自己**（模型套两层也压得平）；**兜底返回 `""` 而不是 `str(value)`**（写个 `"{'foo': 1}"` 进 TEXT 列不会报错，但会在页面上显示一坨 Python 字典字面量，比空串更难发现）。

**`_steps()`**（`writeback.py:58-71`）—— 兼容 `{"steps":[...]}` 和纯字符串列表，输出统一成 `[{step:int, action:str, owner:str}]`（这是 `ai_solution` JSON 列的契约形状，`common/models.py:141`）。第 67 行有个双保险：`step.get("step") if isinstance(step.get("step"), int) else i`——模型给的 `step` 是 `"1"` 这种字符串时用序号 `i` 顶上，不让类型混进 JSON 列。

**`_evidence()`**（`writeback.py:74-79`）—— 只留 dict，`[:8]` 截断。8 条是展示上限，前端证据卡片一屏放 8 条。

写回之后的连锁动作（`writeback.py:123-155`）：

```python
if not ticket.business_line or ticket.business_line == "unknown":
    ticket.business_line = ticket.ai_business_line      # 工单字段反哺，不是覆盖已有值
if not ticket.app_version and extraction.get("app_version"):
    ticket.app_version = extraction["app_version"]      # 抽取结果补空字段
if ticket.status == "pending":
    ticket.status = "pending_confirm"                   # 待处理 → 待确认
```

`pending → pending_confirm` 是业务流程的转折点：客服现在能看到 AI 结论，但采纳还要人点一下（`backend` 的 `adopt_ai` 负责）。**这里没走 `ticket_service`**，是直接改 ORM 对象——这是唯一一处绕过 §3.1 铁律的地方，因为写回发生在 Agent 服务里，它拿不到后端的 service 层。代价是这次状态变更不发 `emit()` 事件，所以「AI 写回」不会触发第二轮 AI 分析（这正是想要的效果，否则会无限循环）。

`OperationLog`（`writeback.py:137-155`）的 `action="ai_analyzed"`，`detail` 里拼了业务线名/问题类型名/置信度/一句话摘要，截 900 字；`meta` 存 `trace_id`/`needs_human`/`chain`/证据条数。这条日志是工单时间线上"AI 干过活"的唯一人类可读凭证。

`AgentRun` 收尾（`writeback.py:157-187`）：

```python
step = AgentStep(run_id=run.id, agent="writeback", status="success", ..., tokens=0, latency_ms=0)
db.add(step); db.flush(); step_id = step.id
run.status = "success"; run.current_agent = "writeback"; run.finished_at = _now()
if run.created_at:
    run.latency_ms = int(max((run.finished_at - run.created_at).total_seconds(), 0) * 1000)
run.tokens = max(run.tokens, int(payload.get("tokens") or 0))
run.steps_count = max(run.steps_count, 0) + 1
```

`AgentStep(agent="writeback")` 让回流自己也进轨迹——它在 `_stats` 里有一份（`runtime.py:135-144`），在 `status()` 里有一项，在大屏上能看到它消费了多少单。`steps_count + 1` 就是把这条 step 算进去：4 个 agent 阶段各加 1，回流再加 1，所以推荐链的 `steps_count = 5`。

`latency_ms` 用 `finished_at - created_at`（墙钟），不是 `payload["latency_ms"]`（阶段耗时求和）。实测 96814 vs 求和 96724，差 90ms＝建 run 到首阶段开始＋最后落库的时间。**大屏上的"平均耗时"读的是这个墙钟值**，含排队与落库开销。

`_now()`（`writeback.py:24-26`）为什么必须是 `datetime.now()`：`common/models.py:33-34` 的默认值就是 naive 本地时间。用 `utcnow()` 写 `finished_at` 会得到"本地 created_at（UTC+8）减 UTC finished_at"= **-8 小时**，`max(...,0)` 把它压成 0，于是每张工单的 `latency_ms` 都是 0，大屏 P95 直接废掉（`AGENTS.md` §3.5）。

最后 `WritebackConsumer.handle()`（`writeback.py:209-226`）有一个顺序细节：

```python
with session_scope() as db:
    result = apply_result(db, payload)          # 内部已 commit
elapsed = int((time.perf_counter() - started) * 1000)    # commit 之后才计时
if result.get("step_id"):
    with session_scope() as db:
        step = db.get(AgentStep, result["step_id"])
        step.latency_ms = max(elapsed, 0)        # 补写
```

回流耗时含落库开销，只能在 commit 之后量。但 step 本身是在 commit **之前**建的（`writeback.py:178`），所以只能开第二个 session 补写一次。多一次 UPDATE，换来的是"回流耗时"这个指标不掺假。

### 2.13 `idempotency.py`：两层键，两种介质

**两层键**：

| 层 | 键 | 代码 |
|---|---|---|
| 事件级 | `{ticket_no}:{event_type}:{version}`（后端给），前面加 `event:` 命名空间 | `runtime.py:252,261` |
| 阶段级 | `{event_key}:{stage}` | `runtime.py:367` |
| 落库键 | `{stage}:{key}`（**反过来拼**） | `idempotency.py:68` |

阶段级为什么必须编进 stage？`ProcessedEvent` 只有**单列唯一**（`common/models.py:204`：`idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)`）。如果只用事件键，同一张工单的 `classify` 插入成功后，`extract` 插同一个键就撞 `IntegrityError`，被判成重复，**链路在第二阶段静默死掉**。`idempotency.py:65-66` 的注释就是这句原话。

**两种介质，同语义**（`idempotency.py:49-79`）：

```python
client = self._client()
if client is not None:
    ok = bool(client.set(f"hm:idem:{stage}:{key}", "1", nx=True, ex=TTL_SECONDS))   # 7 天
    return ok
...
session.add(ProcessedEvent(idempotency_key=f"{stage}:{key}", stage=stage, ticket_no=key.split(":")[0]))
session.commit()          # 唯一约束撞了 → IntegrityError → False
```

Redis 通道 `SET NX EX 604800`（`idempotency.py:20`），DB 通道靠唯一约束 + `IntegrityError`（`idempotency.py:73-76`）。**两条通道返回值语义一致：True=首次，False=重复**。所以 `_execute_stage` 只写一个 `if not acquire(...)`，不用关心后端是哪个。

Redis 抖动会被捕获并降级到 DB（`idempotency.py:60-61`），`_client()` 只探测一次（`idempotency.py:32-34`）——不会每条消息都去 ping 一遍。

`release()`（`idempotency.py:81-98`）删 Redis 键 + 删 DB 行，语义是"处理失败，允许重投"。**但全仓没有一处调用它**（grep `.release(` 零命中）。后果见 5.5。

### 2.14 `tracing.py`：可观测层怎么做到零副作用

四条约束写在模块头（`tracing.py:3-10`），逐条落地：

**默认不 import opentelemetry / langfuse**（`tracing.py:137-148`）：`_build_tracer()` 第一句就是 `if not getattr(settings, "langfuse_enabled", False): return Tracer(None, "disabled")`。开关关着，`from langfuse import Langfuse` 这行永远不执行，SDK 和它依赖的 opentelemetry 一个模块都不加载。

**三段失败全部降级**：`langfuse_enabled=true` 但缺 key → `missing-keys`（`tracing.py:142-145`）；import 炸 → `import-failed:{类型}`（`tracing.py:149-151`）；构造炸 → `init-failed:{类型}`（`tracing.py:160-162`）。`get_tracer()` 自己还套了一层 try（`tracing.py:172-176`），构建函数炸了也返回 `_NullSpan` 版的 tracer。

**span 生命周期手动管**（`tracing.py:83-104`）：

```python
handle, cm = _NULL_SPAN, None
if self._client is not None:
    try:
        cm = self._client.start_as_current_observation(name=name, as_type=kind, **_clean(fields))
        handle = cm.__enter__()          # 手动进
    except Exception as exc:
        log.debug(...); cm, handle = None, _NULL_SPAN     # 开不了就退空对象
try:
    yield handle
finally:
    if cm is not None:
        try:
            cm.__exit__(None, None, None)                 # 手动出，且吞异常
        except Exception as exc:
            log.debug(...)
```

为什么不用 `with self._client.start_as_current_observation(...) as span:`？因为那样 SDK 在 `__enter__`/`__exit__` 里抛的异常会直接穿过 `with` 语句进到业务函数。手动调 `__enter__`/`__exit__` 把两次会抛异常的地方都包在 try 里，**业务函数里抛的异常照旧向上传播**（`finally` 里的 `__exit__` 传的是 `None, None, None`，不会把业务异常替换成 SDK 异常）。

**`_NullSpan` 同形接口**（`tracing.py:40-52`）：`update(**fields) -> self`、`end() -> self`。业务代码写 `tracer.update(span, output={...})` 时不用判断 tracer 开没开——`Tracer.update()` 自己在 `self._client is None` 时直接返回（`tracing.py:108-109`）。

**实测 API 版本钉死**（`tracing.py:12-20`）：注释记录 langfuse 4.15.4 只有 `start_as_current_observation`，v3 的 `start_as_current_start_span`/`start_as_current_generation` 在这版 `hasattr` 为 False。这行注释值钱——没有它，下一个人升级 SDK 后会照着旧文档改回 v3 API，然后整个可观测层静默失效（因为异常都被吞了）。

**请求级元数据**（`tracing.py:37`、`189-202`）：`_TRACE_META` 是 `ContextVar`，`bind_trace_meta()` 在 `with` 块内绑定 `trace_id`/`ticket_no`/`chain`/`run_id`，`harness.py:108` 用 `current_trace_meta()` 读出来塞进 span 的 `metadata`。

## 3. 一条真实调用链

用 2026-11-27 15:35 那次 `WO202611270431`（"升级到 3.2 后连不上家里 WiFi"）逐帧对代码：

| 时点 | 现场 | 代码坐标 |
|---|---|---|
| 15:35:28 | 建单接口返回 `ai_status=queued`（369ms） | 后端 `ticket_service.create_ticket`，本册不展开 |
| 15:35:29 | `事件入队 WO... 链路=recommend 首站=classify 编排=langgraph` | `runtime.py:303` |
| 15:35:29 | `SqliteSaver 不可用，自动降级 MemorySaver` | `runtime.py:517` |
| 15:35:29 | `StateGraph 编译完成：checkpoint=memory recursion_limit=20` | `runtime.py:539` |
| 15:35:29 | `classify` 节点开始跑 | `runtime.py:471` → `runtime.py:355` |
| 15:35:56 | `阶段 classify 完成 → 0.28 (26893ms)` | `runtime.py:436` |
| 15:36:19 | `阶段 extract 完成 → 0.28 (23660ms)` | `runtime.py:436` |
| 15:36:54 | `阶段 recommend 完成 → 0.40 (34805ms)` | `runtime.py:436` |
| 15:37:05 | `阶段 talktrack 完成 → 0.80 (11366ms)` | `runtime.py:436` |
| 15:37:05 | `AI 结果已回流 → done` | `writeback.py:223` |

推演每一步在内存里发生什么：

1. **入队**：`handle_event` 在 `session_scope` 里 acquire 事件键（`runtime.py:261`）→ 读 ticket，`status="pending"` 所以 `chain="recommend"`（`runtime.py:273`）→ 建 `AgentRun(status="running", current_agent="classify")`（`runtime.py:274-284`）→ 组 payload，`tokens=0, latency_ms=0`（`runtime.py:287-295`）→ `ticket.ai_status="processing"`（`runtime.py:298`）→ commit。
2. **选路**：`chain_plan("recommend", payload)` 走到 `graph.py:127`，得 `["classify","extract","recommend","talktrack","result"]`，首站 `classify`。
3. **建图**：`_ensure_graph()` 首次编译，`build_graph` 按 spec 加 6 个节点、1 条条件边、4 条固定边、`writeback→END`（`graph.py:200-212`），`MemorySaver` 兜底。
4. **classify**：节点构造信封（`runtime.py:452-463`）→ `_execute_stage` acquire `{event_key}:classify`（`runtime.py:367-374`）→ `get_agent("classify")` 跑 Harness → 落 `AgentStep(agent="classify")`（`runtime.py:406-423`）→ `run.steps_count=1`（`runtime.py:427`）→ payload 里写 `classification`（`runtime.py:391`）。条件边读 `state["chain"]="recommend"` 得 `"extract"`（`graph.py:165`）。
5. **extract / recommend / talktrack**：同一套流程，`steps_count` 累到 4，`payload["tokens"]` 累到 60669，`payload["latency_ms"]` 累到 96724。
6. **writeback 节点**：`_graph_writeback_node` 调 `handle_result`（`runtime.py:486`）→ `apply_result` 写 16 个字段、`ai_status="done"`、`pending→pending_confirm`、`OperationLog(action="ai_analyzed")`（`writeback.py:97-155`）→ 补一条 `AgentStep(agent="writeback")`，`steps_count = 4+1 = 5`（`writeback.py:187`）→ `run.status="success"`，`latency_ms = 96814`（`writeback.py:181-185`）→ commit。
7. **读库对账**：`runs` 表这一行 `steps_count=5, latency_ms=96814, status=success`；`agent_steps` 五行；工单 `ai.model == ""`（见 5.1）。

注意第 6 步的时间差：四个阶段加起来 96724ms，run 记 96814ms，多出 90ms。这 90ms 就是"墙钟减阶段和"的差额——建 run 之后到 classify 真正开始（含 `_ensure_graph` 编译、信封构造）、以及最后写库的时间。

## 4. 设计决策与反事实

| 决策 | 代码位置 | 不这么做会怎样（具体故障形态） |
|---|---|---|
| 流程顺序写死在 `GRAPH_SPEC`，模型不决定下一跳 | `graph.py:39-75` | 模型对同一张工单给出不同顺序；重跑结果不一致，线上问题复现不了 |
| 一份 spec 派生两种模式 | `runtime.py:57-58` + `graph.py:90-136` | 手写两份顺序，改一处漏一处；topic 模式跑 4 段、langgraph 跑 5 段，同一工单两种结果 |
| 条件边是纯函数，只读 `chain`/`verdict` | `graph.py:162-165` | 图重放时读到不同 payload 片段，同一 state 走两个分支；checkpoint 恢复后链路分叉 |
| `verdict` 在链路开始前算好并提到 state 顶层 | `runtime.py:296-297`、`runtime.py:554` | 条件边要等一个"还没跑的阶段"产出，只能靠边跑边判，或让条件边去查库 |
| `RECURSION_LIMIT=20` | `graph.py:31`、`runtime.py:560` | 条件边写错成环时进程被转死；`ainvoke` 永不返回，工单永远 `processing` |
| langgraph 模式不订阅阶段 topic | `runtime.py:193-200` | 节点 + 消费者双跑：同一阶段执行两次，第二次被幂等挡住但**继续推进**，下游阶段跑两遍，token 翻倍、`AgentStep` 重复 |
| 图终点直接调 `handle_result`，不 publish | `runtime.py:483-490` | 自己订阅 `Topics.RESULT`，结果处理两遍；工单时间线出现两条"AI 完成分析"，`steps_count` 变 6 |
| 两条路径共用 `_execute_stage` | `runtime.py:355`、`runtime.py:342`/`471` | 两套阶段执行逻辑各自演进；幂等键格式、token 累加、`AgentStep` 形状分叉，大屏指标对不上 |
| 幂等在 `agent.run` 之前 | `runtime.py:372-374` | 重复消息照样烧一遍 LLM；一次重复投递就等于一次全额 token |
| `elapsed` 上界夹到 `agent_timeout_seconds` | `runtime.py:385-387` | 进程挂起/网络重传量出 30 分钟样本，进 `AgentStep`、`AgentRun`、大屏 P95，一张卡被一个脏样本废掉 |
| 回流耗时在 commit 之后量，再补写 step | `writeback.py:215-221` | 在 commit 前量，漏掉落库开销；回流耗时永远偏小，慢的时候看不出来 |
| `_now()` 用 `datetime.now()` | `writeback.py:24-26`、`common/models.py:33-34` | 用 `utcnow()` 得 -8 小时，`max(...,0)` 压成 0，每单 `latency_ms=0`，大屏 P95 归零 |
| 阶段键编进 stage 才落库 | `idempotency.py:65-68` | 单列唯一约束下，`classify` 插过的键让 `extract` 撞 `IntegrityError`，链路在第二阶段静默死 |
| `ProcessedEvent` 单列唯一 | `common/models.py:204` | 加复合唯一（key+stage）也能解，但改表要删库重建（无迁移工具） |
| 写回前三个归一器 | `writeback.py:33-79` | `dict` 进 TEXT 列 → `sqlite3.ProgrammingError` → 整条回流丢失 → 工单卡 `processing`，日志只有 `writeback.py:226` 一行 exception |
| `tracing` 默认不 import SDK | `tracing.py:137-138` | 默认路径拉起 opentelemetry，启动多几百 ms，且 SDK 的 atexit flush 在容器里报错 |
| span 手动 `__enter__`/`__exit__` | `tracing.py:88-104` | SDK 抛异常穿过 `with`，把业务异常顶掉；一个观测层故障变成一次链路失败 |

## 5. 坑与陷阱

### 5.1 `ticket.ai_model` 恒为空串（已验证缺陷）

**现象**：每张跑完 AI 的工单，`ai_model` 都是 `""`。实测 `WO202611270431` 的 `ai.model == ""`。

**根因**：`writeback.py:113-118` 的取值链三个 fallback 全落空：

```python
ticket.ai_model = (
    payload.get("model")                              # ① 从不被写
    or (recommendation.get("mode") or classification.get("mode") or "")   # ② 键不存在
    or ticket.ai_model or ""
)
```

① `runtime._execute_stage` 往 payload 里写的键只有 `classification`/`extraction`/`recommendation`/`talktrack`/`deposit`/`tokens`/`latency_ms`（`runtime.py:389-404`），`"model"` 一次都没写。真正带模型名的是 `output.trace["model"]`，它只进了 `AgentStep.model`（`runtime.py:418`）。

② `mode` 在 `AgentOutput` 对象上（`agents.py:84` 定义字段，`agents.py:469` 传 `mode=res.mode`），`data` 里没有。recommend 的 prompt 只要 `summary / steps / confidence / needs_human / human_reason`（`agents.py:457-459`）。理论上 `_pick()`（`agents.py:621-627`）会保留模型额外返回的键，所以精确表述是：**除非模型自己编出一个 `mode` 键，否则这条链恒得空串**；实测为空。

**修法**：`_execute_stage` 把 `output.trace["model"]` 顺手写进 payload——`payload.setdefault("model", (output.trace or {}).get("model") or "")`，一行。

**防复发**：`tests/` 里没有覆盖 `ai_model` 的断言。加一条"跑完推荐链后 `ticket.ai_model` 非空"的测试即可，或者让 `status()` 暴露最近一次 `AgentStep.model`，让空值一眼可见。

### 5.2 加阶段漏改 spec → 工单卡 `processing`，无 traceback

**现象**：页面不报错，日志没有 ERROR，工单 `ai_status` 停在 `processing`，`AgentStep` 少一段，DLQ 里有一条 `stage X 无后继`。

**根因**：`GRAPH_SPEC["chains"]` 没加新阶段。于是在 topic 模式：`chain_plan()` 返回的 plan 里没有它 → `next_stage()` 抛 `ValueError` 被吞成 `None`（`graph.py:132-135`）→ `handle_stage` 拿到 `None` 投 DLQ 然后 `return`（`runtime.py:349-352`）。整条路**没有一处抛异常**，`ai_status` 还是 `handle_event` 那一行设的 `"processing"`（`runtime.py:298`）。

**修法**：往 `graph.py:46` 加节点、`graph.py:62-66` 加到对应 chain、`graph.py:55-60` 加边、`graph.py:68-74` 加分支目标，共四处都在**同一个 dict** 里。

**防复发**：`build_graph()` 的 `missing` 检查（`graph.py:195-197`）只覆盖"节点有实现"，不覆盖"stage 在某条 chain 里"。可以加一条断言：`set(agent_stages()) - set(chain) == 空`，在模块 import 时跑。

### 5.3 模型把字段再包一层 → 整条回流丢失

**现象**：五个阶段全 success，`AgentStep` 齐全，工单卡 `processing`，日志只有 `回流失败 ... type 'dict' is not supported for binding`。

**根因**：`talk_track` 返回 `{segments:[…], talk_track:"…"}`，直塞 `ai_talk_track`（TEXT 列）触发 `sqlite3.ProgrammingError`。`apply_result` 整个事务回滚，`ai_status="done"` 也没落库。

**修法**：`writeback.py:33-55` 的 `_text()`，首选键 `talk_track`，再兜 `segments` 拼接，最后 `""`。

**防复发**：`tests/test_writeback_shapes.py` 专门喂三种畸形输入（嵌套 dict / 纯字符串列表 / `{"steps":[...]}`）。新增 TEXT 字段时复用 `_text()`，不要自己 `str()`。

### 5.4 双模式双跑

**现象**：同一张工单 `AgentStep` 里 `extract` 出现两条，token 大约是正常值的两倍。

**根因**：langgraph 模式下还订阅了阶段 topic。历史代码在 `start()` 里无条件 `for stage, (topic, group) in STAGE_TOPICS.items(): bus.subscribe(...)`。

**修法**：`runtime.py:193-200` 用 `if self.orchestrator == "topic"` 把它关进分支，else 只记一行 info。

**防复发**：`runtime.py:200` 的日志是唯一的运行时证据——启动日志里出现"阶段 topic 不订阅"，说明走的是图模式；如果同一个进程既打印这句又打印阶段消费日志，就是双跑了。

### 5.5 `release()` 定义了但没人调

**现象**：一条事件处理失败后，同一个 `idempotency_key` 重投再也进不来。

**根因**：`idempotency.py:81-98` 的 `release()` 全仓零调用点。`handle_event` 在 `runtime.py:261` acquire 之后，无论后面抛什么异常（`runtime.py:321-325` 只投 DLQ），键都不释放。DB 通道没有 TTL（`idempotency.py:20` 的 7 天只作用于 Redis），所以是**永久**。

**修法**：`handle_event` 的 `except` 分支加一行 `self.idempotency.release(f"event:{key}", stage="orchestrator")`。

**防复发**：目前"重跑"只能走 `trigger()`（`runtime.py:655-671`），它自己造新键 `f"{ticket_no}:manual:{new_trace_id()[:8]}"`（`runtime.py:667`）。这个绕法有效但隐式——重投消息和手动重跑是两条不同的路，运维要知道区别。

### 5.6 `handle_result` 的计数会把失败算成成功

**现象**：`status()["agents"]` 里 `result.processed` 一直涨，但 `writeback.failed` 也在涨。

**根因**：`runtime.py:584-587` 的 `stat["processed"] += 1` 在 `writeback.handle` 之后无条件执行，而 `handle` 内部把异常吞了（`writeback.py:224-226`）。

**修法**：让 `handle` 返回布尔，`handle_result` 按返回值分别加 `processed`/`failed`。

**防复发**：大屏看回流健康度要看 `writeback.failed`（`runtime.py:726`），不要只看 `result.processed`。

### 5.7 两个名字指同一个终点：`result` 与 `writeback`

`RESULT_STAGE = "result"`（`graph.py:34`）是 plan 里的阶段名，`GRAPH_SPEC["terminal"] = "writeback"`（`graph.py:43`）是图里的节点名。topic 模式的 `_dispatch` 用 `if stage == RESULT_STAGE` 判断要不要投 `Topics.RESULT`（`runtime.py:590-592`），图模式用 `writeback` 当节点名（`runtime.py:496`）。

两个名字都合理（一个是"阶段"，一个是"节点"），但排查时要记住：日志里 `stage=result` 指的是投递阶段，`AgentStep.agent="writeback"` 指的是那条落库记录。搜日志时两个关键词都要搜。

## 6. 与其他册的关系

**上游**：

- `common/events.py`（01 册）：`Topics` 常量的值就是 `GRAPH_SPEC` 里 `topic` 字段的值（`graph.py:47-52` 全部引用 `Topics.*`）。改 topic 字符串要改 `common`，本册四处的派生全部跟着变。
- `common/models.py`（01 册）：`AgentRun`/`AgentStep`/`ProcessedEvent` 的列形状决定了本册能写什么。`ProcessedEvent` 的**单列唯一**是 2.13 整节的起因。
- `common/ai_contract.py`（01 册）：`AGENTS`/`AGENT_LABELS` 决定大屏上阶段的中文名。

**下游**：

- `agent_service/app/agents.py`（04 册）：`get_agent(stage)` 按名字取 Agent 实例（`runtime.py:383`）。本册只管"调谁"，不管"怎么跑"——Harness 循环、工具调用、降级都在 04 册。
- `backend/app/api/*`（02 册）：`GET /api/agent/status` 直接返回 `status()`（`runtime.py:676-727`），大屏的 `orchestrator`/`chains`/`agents`/`counters` 全部来自这里。改 `status()` 的字段名等于改前端。
- 前端大屏（06 册）：读 `avg_latency_ms`（`runtime.py:689`），所以 5.6 和 `elapsed` 夹断（2.8）都直接影响那张卡。

**改动波及面**：

- 改 `GRAPH_SPEC` → 图结构、topic 订阅、三联派生、`status()` 的 `chains` 一起变。
- 改 `payload` 的键名 → `writeback.apply_result` 六处 `.get()` 静默读空，工单卡片变空白。
- 改 `ai_status` 的取值 → 前端状态标签、`backend` 的采纳逻辑、大屏的完成率统计三处同时坏。

## 7. 自测 10 问

1. `STAGE_TOPICS` 定义在 `runtime.py:57`，为什么说"加阶段只改 `graph.py`"？这条派生链上每一步的输入输出分别是什么？
2. `route_after_classify` 为什么只读 `chain`/`verdict`，不读 `state["payload"]`？如果它读了呢，哪一类场景会给出两个不同的下一站？
3. `GRAPH_SPEC["chains"]` 里没有 `result`，但 `chain_plan()` 的结果末尾有。这个 `+ [RESULT_STAGE]` 解决了什么问题？又带来了哪个"两个名字"的麻烦？
4. `next_stage()` 返回 `None` 的两条路径分别在什么条件下发生？落到 `handle_stage` 之后，工单的 `ai_status` 是什么值、谁会看到错误？
5. langgraph 模式下如果误订阅了阶段 topic，第一处异常会出现在哪里？为什么阶段级幂等挡不住这个问题？
6. `_graph_writeback_node` 为什么不 publish 一条 `Topics.RESULT`？如果不小心 publish 了，`runs` 表的哪个字段会先露馅？
7. `elapsed = min(elapsed, agent_timeout_seconds*1000)` 这一行保护的是哪个指标？被它截断的样本真实耗时是多少，为什么这个数字不可信？
8. `ProcessedEvent` 只有单列唯一，如果不把 `stage` 编进键，`classify` 和 `extract` 之间的冲突会以什么异常形式出现、被谁吞掉？
9. `_text()` 为什么在 dict 里一个可读键都找不到时返回 `""` 而不是 `str(value)`？后者的故障形态是什么？
10. `writeback._now()` 换成 `datetime.utcnow()` 之后，第一个变坏的数字是哪一个？它怎么一路传到前端大屏？
