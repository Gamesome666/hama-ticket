# 04-Agent智能体与Harness

> 这一册只讲四件事：Harness 怎么把大模型关进笼子、六个工具各自补哪一路证据、五个 Agent 的确定性兜底怎么写、技能为什么只给模型一句话。对应源码 `agent_service/app/harness.py`（309 行）、`tools.py`（146 行）、`agents.py`（672 行）、`skills.py`（141 行）。

## 0. 这一册要解决的问题

把「让大模型读懂一张工单」做成一条不会把业务拖死的流水线。

最省事的写法是一次 prompt 塞进工单正文 + 全部知识库 + 所有处理规则，让它吐一段 JSON。这个写法在 demo 里能跑，真实工单里有三个必死点：知识库塞不进 prompt；模型不知道要查什么，就没法查；模型抽一次风，整条链 500，工单卡在 `processing`。

Harness 把方向反过来。prompt 里只放「你是谁 + 合法取值 + 技能目录」；证据由模型自己调工具去取；外层用超时、轮数、降级三把锁把循环关住（`harness.py:154`、`harness.py:171`、`harness.py:292-309`）。每个 Agent 另外自带一套纯 Python 启发式，模型不可用时顶上，`mode` 字段从 `live` 变成 `heuristic`，卡片照样出。

所以这一册要回答的不是「Agent 怎么调模型」，而是「模型这一环坏掉时，业务为什么还能继续」。

## 1. 核心概念表

| 术语 | 一句话解释 | 代码位置 |
|---|---|---|
| Harness | 包住「模型调用 + 工具执行」的循环壳，管轮数、超时、降级 | `agent_service/app/harness.py:67` |
| 轮次 round | 一次「模型说话 → 执行它要的工具 → 结果回灌」的完整回合 | `agent_service/app/harness.py:171` |
| observation | 工具执行结果，以 `{"role":"tool"}` 消息回灌给模型 | `agent_service/app/harness.py:268-275` |
| tool schema | 给模型看的函数声明（名、描述、JSON Schema 参数） | `agent_service/app/harness.py:36-40` |
| 降级 degrade | 超时 / 异常 / LLM 不可用 / 轮数耗尽时切换到确定性逻辑 | `agent_service/app/harness.py:292-309` |
| `mode` | `live` 走真模型，`heuristic` 走兜底，`deterministic` 完全不碰模型 | `harness.py:47`、`agents.py:568` |
| fallback | Agent 提前算好的启发式结果，作为降级时的 data | `agents.py:389`、`agents.py:455` |
| trace | 一次运行的 rounds / tool_calls / degraded / degrade_reason / steps | `agent_service/app/harness.py:55-64` |
| stage | 阶段名，决定挂哪本技能、发哪个 Topic | `agents.py:386`、`skills.py:34-48` |
| chain | 链路名，`recommend` 或 `closure`，决定跑哪几个阶段 | `agent_service/app/graph.py:62-66` |
| snapshot | 工单的只读快照，`AgentContext.snapshot` | `agents.py:68`、`runtime.py:288` |
| payload | 阶段之间传递的累积结果，各阶段的 data 往里塞 | `agents.py:72`、`runtime.py:390-401` |
| evidence | 检索出的证据条目，`source_type/source_id/title/snippet/score` | `agent_service/app/retrieval.py:78-86` |
| graph_context | 本体图给出的模块、版本、方案模式上下文 | `agent_service/app/graphrag.py:212` |
| skill | 挂在某个 stage 上的处理规范文档，正文按需加载 | `skills.py:23-108` |
| 渐进加载 | system prompt 只放一句话简介，正文靠 `load_skill` 取 | `skills.py:99-108`、`tools.py:68-71` |
| TTL 缓存 | 技能列表按 stage 缓存 2 秒，过期重查库 | `skills.py:36-38` |
| `needs_human` | 模型/启发式给出的「转人工」判断 | `agents.py:177`、`agents.py:278` |
| pattern | 方案模板类型：`upgrade_guide` / `clear_cache` / `generic_triage` | `agents.py:261-276` |

## 2. 代码走读

按「一次阶段执行」的真实顺序推进：契约 → 基类拼 prompt → Harness 外层 → 循环体 → 工具执行 → 降级 → 六个工具 → 技能 → 五个 Agent 的兜底算法。

### 2.1 三个契约：AgentContext / AgentOutput / HarnessResult

`AgentContext` 是阶段执行时手边能拿到的一切（`agents.py:65-76`）：`db` 会话、`snapshot` 工单快照、`run_id`、`trace_id`、`chain`、`payload`。`payload` 是唯一可写的东西——阶段之间只通过它传值，`runtime.py:390-401` 按 stage 名把 data 塞进对应键（`classification` / `extraction` / `recommendation` / `talktrack` / `deposit`）。

```python
# agents.py:65-76
@dataclass
class AgentContext:
    db: Session
    snapshot: Dict[str, Any]
    run_id: int
    trace_id: str
    chain: str = "recommend"
    payload: Dict[str, Any] = field(default_factory=dict)
```

`AgentOutput` 是阶段的产出（`agents.py:79-88`）：`agent`、`data`、`status`、`mode`、`tokens`、`confidence`、`trace`、`error`。注意这里有两个「confidence」层面的东西：`data["confidence"]` 是模型/启发式对业务判断的自信，`AgentOutput.confidence` 是给大屏和写回用的那个数（`agents.py:402`、`agents.py:428`、`agents.py:471`、`agents.py:502`）。两者不一定相等，后面第 3 节会看到它带来的困惑。

`HarnessResult` 是 Harness 自己的账本（`harness.py:43-64`），`trace()` 固定输出七个键：`mode / rounds / tool_calls / tokens / degraded / degrade_reason / steps`。前端能显示「降级」而不是一片空白，全靠这七个键——`steps` 里还有每一轮的 `ms`、`tokens`、工具名和 `ok`。

### 2.2 BaseAgent：system 里放什么、task 里放什么

`_system()` 只做三件事（`agents.py:333-341`）：

```python
# agents.py:336-341
return (
    f"你是黑马学习机（hm-pad）智能工单系统的「{self.name}」Agent。"
    "只输出一个 JSON 对象，不要解释、不要 markdown。"
    "证据不足时必须把 needs_human 置为 true，宁可转人工，不可误导用户。\n"
    f"{_ontology_catalog()}\n{skill_block}\n{extra}"
)
```

第二行是格式约束（防止模型前面写一段「好的，我来分析」），第三行是业务底线（宁可转人工不可误导），`_ontology_catalog()` 把三类实体的 code=中文名全列出来（`agents.py:375-380`），最后一行才是本阶段的技能目录和任务描述。

`_ontology_catalog()` 只列 `business_line`、`problem_category`、`function_module` 三类，共 6 + 10 + 9 条（`common/ontology.py:60-91`）。这不是随便挑的：分类阶段要在这三类里选值，其余类型（机型、版本、方案模式）模型不需要自己编。

`_task()` 拼的是两段 JSON（`agents.py:343-360`）：`ticket` 快照（正文截 2000 字）+ `previous`。关键点在 `previous` 是**调用方显式挑过的切片**，不是整包 payload：ExtractAgent 只传 `{"classification": ...}`（`agents.py:415`），RecommendAgent 传 `classification + extraction + evidence + graph_context`（`agents.py:449-454`），TalkTrackAgent 只传 `recommendation + extraction`（`agents.py:486`）。所以上下文不会随阶段线性膨胀——这是 prompt 体积的第一道闸。

`_run_harness()` 每次现场 new 一个 Harness（`agents.py:362-372`），把 `build_tools(ctx.db, ctx.snapshot, self.stage)` 的结果塞进去，并把 trace_id / chain / run_id / ticket_no / stage 作为 meta 带进 span。Harness 没有跨阶段复用实例——无状态，省掉了「上一单的工具列表污染下一单」这类问题。

### 2.3 Harness.run：超时是包住整个循环的

```python
# harness.py:152-158
started = time.perf_counter()
try:
    return await asyncio.wait_for(self._loop(messages, result), timeout=self.timeout)
except asyncio.TimeoutError:
    log.warning("Agent %s 超时 %.1fs，降级", self.agent, self.timeout)
    result.steps.append({"type": "timeout", "at_ms": int(self.timeout * 1000)})
    return self._degrade(result, fallback, "timeout")
```

`timeout` 来自 `settings.agent_timeout_seconds`（`harness.py:81`），config 默认 180 秒（`common/config.py:89`），本机 `.env:61` 覆盖成 **120 秒**。注意它包的是 `_loop` 整个协程，不是单轮——6 轮 LLM + 十几次工具调用共用一个 120 秒预算。真实链路单阶段 10–37 秒，余量够；某个工具突然卡住 90 秒，这一阶段就只剩 30 秒给剩下的轮次。

`finally` 里无条件补一条 `elapsed_ms`（`harness.py:163-164`），所以哪怕超时，`steps` 里也能量出真实耗时。异常分支同理，把异常类名写进 `degrade_reason`（`harness.py:159-162`），形如 `error:TimeoutException`，比一句 "error" 有用得多。

### 2.4 _loop：一轮到底发生什么

```python
# harness.py:171-186
for round_no in range(1, self.max_rounds + 1):
    result.rounds = round_no
    ...
    res: LLMResult = await asyncio.to_thread(
        llm.chat,
        messages,
        tools=schemas or None,
        temperature=self.temperature,
        max_tokens=1600,
    )
```

`max_rounds` 来自 `settings.agent_max_rounds`（`harness.py:80`），默认 6，本机 `.env:60` 也是 6。`temperature=0.15`（`harness.py:75`）、`max_tokens=1600` 每轮——1600 够模型说一段推理加一个 JSON，不够它长篇大论，这本身就是约束。

`tool_choice="auto"` 不在 harness 里传，它在 `common/llm.py:150-152`：只要 `tools` 非空，客户端就补上 `tools` 和 `tool_choice: "auto"`。所以「让不让模型调工具」由 harness 传不传 schemas 决定，`tools=schemas or None` 就是这个开关。

模型回了 `tool_calls` 之后（`harness.py:218-276`）：

1. 先把模型这条消息原样 append 回 messages（`harness.py:219-225`），带 `tool_calls` 字段——协议要求，不回填的话下一轮工具结果没有对应的 call id；
2. 逐个解析 `function.arguments`，`json.loads` 失败就退化成 `{}`（`harness.py:230-233`），不让「模型吐了半个 JSON 参数」炸掉整轮；
3. `_call_tool` 执行，记录 `ms` 和 `ok`（`harness.py:241-253`）；
4. 把结果 `json.dumps` 成字符串，截 `[:4000]`，作为 `{"role":"tool","tool_call_id":...,"name":...,"content":...}` 回灌（`harness.py:268-275`）；
5. `continue` 进入下一轮，让模型看着 observation 决定下一步。

没有 `tool_calls` 时就是收尾（`harness.py:278-285`）：`extract_json(res.text)` 抠 JSON，抠不出来就把整段文本塞进 `{"summary": ...}`，`mode="live"`，返回。这个兜底很实在——模型忘了输出 JSON 时，至少还有一段人话能给客服看。

### 2.5 _call_tool：异常必须被吃掉

```python
# harness.py:86-96
tool = self._by_name.get(name)
if tool is None:
    return {"error": f"unknown tool: {name}"}
try:
    if asyncio.iscoroutinefunction(tool.handler):
        return await tool.handler(args)
    return await asyncio.to_thread(tool.handler, args)
except Exception as exc:
    log.warning("工具 %s 执行失败：%s", name, exc)
    return {"error": str(exc)}
```

三件事叠在一起：

- **未知工具名不抛**，返回 `{"error": "unknown tool: xxx"}`。模型幻觉出一个不存在的工具，得到的就是一句错误说明，下一轮它会换个工具。
- **同步工具丢进线程池**。六个工具全是同步的（SQLAlchemy 查询、numpy 检索），直接 `await` 会阻塞事件循环；`asyncio.to_thread` 把它们挪到默认线程池（`harness.py:93`）。
- **任何异常转成 observation**。这是全项目最关键的一行设计：一次 SQL 报错 / 一次模型参数不合法，变成模型看得见的一句话，模型可以换参数重试；而不是 `StageFailed` → DLQ → 工单卡在 `processing`。

`llm.chat` 同理走了 `to_thread`（`harness.py:180-186`），因为 `LLMClient` 用的是同步 `httpx.Client`（`common/llm.py:92-102`）。一次 LLM 调用 20 秒，如果直接在协程里同步等，`HM_AGENT_CONCURRENCY=4` 的四个并发阶段会退化成串行。

### 2.6 轮数耗尽与 _degrade

`for` 循环自然结束后是这段（`harness.py:287-290`）：

```python
# harness.py:287-290
# 轮数用尽：最后一次输出若可解析就用，否则降级
if result.data:
    return result
return self._degrade(result, None, "max-rounds")
```

意图是「最后一次输出若可解析就用」，但 `result.data` 只在收尾分支赋值（`harness.py:281`），那个分支会立刻 return。也就是说走到第 288 行时 `result.data` 必然是空 dict，`if` 永远不成立——这段实际上等价于无条件 `_degrade(..., "max-rounds")`。这是真实存在的死分支，第 5 节展开。

`_degrade()` 是降级的唯一出口（`harness.py:292-309`）：

```python
# harness.py:298-308
result.mode = "heuristic"
result.degraded = True
result.degrade_reason = reason
if fallback is not None:
    try:
        result.data = fallback() or {}
    except Exception as exc:
        log.warning("Agent %s 降级逻辑失败：%s", self.agent, exc)
        result.data = {}
        result.degrade_reason = f"{reason}+fallback-error:{type(exc).__name__}"
result.steps.append({"type": "fallback", "reason": result.degrade_reason})
```

三个字段一起改：`mode="heuristic"`、`degraded=True`、`degrade_reason`。fallback 自己抛异常也被兜住，reason 拼成 `timeout+fallback-error:KeyError`，一眼能看出是兜底逻辑写错了还是模型挂了。

调用 `_degrade` 的地方有四处，区别很重要：

| 位置 | 传的 fallback | 场景 |
|---|---|---|
| `harness.py:146` | Agent 给的 fallback | LLM 未配置 / 熔断中，`llm.available` 为假 |
| `harness.py:158` | Agent 给的 fallback | 整个循环超时 |
| `harness.py:162` | Agent 给的 fallback | 循环内任何未捕获异常 |
| `harness.py:216` | **None** | 某一轮 `res.mode != "live"`（HTTP 失败、解析失败） |

第四处容易被忽略：轮内失败时 fallback 丢了。这时 data 是空的，靠 Agent 那边的 `_pick(res.data, heuristic)` / `_normalize_classification(res.data, heuristic)` 用启发式补齐（`agents.py:396`、`agents.py:422`、`agents.py:462`、`agents.py:490`）。所以「降级后卡片仍然完整」这条承诺是两段代码共同兑现的：Harness 负责标记，Agent 负责填肉。

### 2.7 tools.py：实际是六个工具

`build_tools(db, snapshot, stage)` 用闭包把 `db`、`snapshot`、`stage` 固定进去（`tools.py:17-19`），返回一个 `List[Tool]`。模型看不到 `db` 参数——省掉一类「模型自己编 session」的胡闹，也让每个工具的 JSON Schema 保持最小。

| 工具 | 参数 | 返回 | 补哪一路证据 | 行号 |
|---|---|---|---|---|
| `vector_search` | `query` / `top_k` / `doc_types[]` | `hits[{doc_id,type,title,snippet[:400],score}]` | 语义检索，业务文档 + 历史案例 | `tools.py:21-37` |
| `graph_query` | `codes[]` / `depth` | `{nodes, edges}` 多跳子图 | 本体结构：问题→模块→版本→方案 | `tools.py:39-42` |
| `ticket_query` | `business_line` / `problem_type` / `limit` | `tickets[{ticket_no,title,status,resolution[:200],...}]` | 同类历史工单的真实处理结果 | `tools.py:44-66` |
| `load_skill` | `slug` | `{slug,found,body[:4000]}` | 处理规范正文（渐进加载的第二段） | `tools.py:68-71` |
| `read_knowledge_doc` | `doc_id` | `{title,doc_type,content[:4000]}` | 命中后按 doc_id 展开全文 | `tools.py:77-87` |
| `request_human` | `reason` | `{handoff:true,reason,queue}` | 转人工信号 | `tools.py:73-75` |

几个细节值得单独说：

`vector_search` 自己做了一次 store 查询（`tools.py:25`），`doc_types` 用 `set()` 包一下（`tools.py:25`），空列表当 None 处理。snippet 只回 400 字（`tools.py:32`）——五条命中也就 2000 字，模型能一次看完再决定展开哪条。

`graph_query` 的默认值是 `[business_line, problem_type]`（`tools.py:40`）。模型不传参数时，它至少会拿到当前工单在体系里的位置，而不是空手而归。

`ticket_query` 是唯一一个查工单表的工具，返回里刻意去掉 `content`，只留 200 字的 `resolution_note`（`tools.py:60`）。历史工单正文动辄上千字，塞进去只会挤占上下文。

`read_knowledge_doc` 是把正文按 chunk 拼回来再截 4000（`tools.py:82-87`）。它是「检索 → 再检索」这条链的第二步：先 `vector_search` 拿到 `doc_id`，再按 id 展开，避免第一步就把全文塞进 prompt。

`request_human` 只返回一个布尔和原因（`tools.py:75`）。全仓库没有任何地方读这个 `handoff` 字段——它不是给业务的，是给模型的：让模型有个「明确表达转人工」的动作，从而更容易在最终 JSON 里把 `needs_human` 置 true。真正落库的 `ai_need_human` 来自 classification / recommendation 的 `needs_human`（`writeback.py:101-102`）。

### 2.8 skills.py：为什么只给一句话

`SkillRegistry` 是进程内单例（`skills.py:134-141`），缓存结构是 `{stage: (时间戳, 技能列表)}`（`skills.py:25`）。`_load()` 每次先看缓存是否在 TTL 内（`skills.py:36-38`），过期才查库，且只查 `status == "published"` 的技能（`skills.py:44`）。TTL 默认 2 秒（`common/config.py:90`），本机 `.env:63` 也是 2。

`prompt_block(stage)` 只输出 slug + 一句话简介（`skills.py:99-108`）：

```python
# skills.py:103-105
lines = ["可用技能（渐进加载，需要时调用 load_skill 拉取正文）："]
for s in summaries:
    lines.append(f"- {s['slug']}：{s['description'] or s['name']}")
```

正文要模型自己调 `load_skill` 才拿得到，最多 4000 字（`tools.py:71`）。为什么这么设计：技能正文是给人看的规范文档，一篇一两千字，五个 stage 全塞进 system prompt，每一轮都要重发一遍。模型调三次工具就是三轮，prompt 里那段固定文本被重复计费三轮，还稀释注意力。给一句话简介等于给目录，需要哪篇取哪篇。

`prompt_block` 还留了 `loaded` 参数（`skills.py:106-107`），可以把已加载的正文以 `### 已加载技能 xxx（v3）` 的形式追加 1800 字。设计意图是给「一次性预加载」留口子，目前没有调用点。

热更新是这么闭环的：后端发布技能时调 `registry.invalidate()`（`backend/app/api/routers/skills.py:215,250,287,334,358`），清缓存并 `_version += 1`（`skills.py:30-32`）。单进程（`HM_AGENT_EMBEDDED=true`）时后端和 Agent 共用同一个单例，发布后下一单立刻生效。分容器部署时后端清的是自己那份，agent 进程只能等 2 秒 TTL 过期——这就是 TTL 存在的真实原因，不是「优雅」。

### 2.9 五个 Agent：每个都先算一遍启发式

五个子类的骨架完全一样：先算 heuristic → 作为 lambda 传进 `_run_harness` → 拿到结果后用 `_pick` / `_normalize_*` 和启发式合并 → 包成 `AgentOutput`。差别在算法和字段。

**ClassifyAgent（stage=routing，`agents.py:384-404`）**

输入只有工单快照。`classify_heuristic` 先把正文小写，拿 `PROBLEM_KEYWORDS` 十类词表逐类计分（`agents.py:33-44`、`agents.py:121-131`），命中一个词 +1；如果该类别的中文名（`name_of`）也出现在正文里，再 +2（`agents.py:126-128`）。然后：

```python
# agents.py:157-161
problem, hits = scored[0]
runner_up = scored[1][1] if len(scored) > 1 else 0
confidence = 0.55 + min(0.2, 0.05 * hits)
if hits - runner_up >= 2:
    confidence += 0.1
```

基数是 0.55，每命中一个词 +0.05，最多 +0.2；领先第二名 2 分以上再加 0.1。命中已知问题（`KNOWN_ISSUES`，`common/ontology.py:155-171`）再 +0.08（`agents.py:172-174`），最后封顶 0.96（`agents.py:175`）。

业务线不走词表，走本体：`business_lines_for()` 从 `STATIC_RELATIONS` 里筛 `APPEARS_IN` 边，按权重降序取第一条（`agents.py:134-141`）。本体没有对应边时才退到 `LINE_KEYWORDS` 词表（`agents.py:164-169`）。

转人工判断在 `agents.py:176-177`：置信度低于 0.55，或者正文里出现 `URGENT_WORDS`（投诉、退款、12315、孩子等着用、数据丢失……`agents.py:55`）任一，`needs_human=True`。舆情词不管置信度多高都要人看——这条规则写在启发式里，所以降级时也生效。

模型返回后 `_normalize_classification` 做校验（`agents.py:590-618`）：把模型给的 business_line / problem_type 归一化后，只接受 `STATIC_ENTITIES` 里存在的 code（`agents.py:594-605`），confidence 夹到 0~1（`agents.py:606-610`），最后补两个 `*_label` 给前端（`agents.py:616-617`）。这一段是「模型不许自创 code」的第二道闸，第一道在 system prompt 的可选值清单里。

**ExtractAgent（stage=extract，`agents.py:407-430`）**

三条正则（`agents.py:57-59`）：

```python
DEVICE_RE = re.compile(r"(hm[ _-]?pad[ _-]?(?:x1|x2|pro)|学习机\s*(?:x1|x2|pro))", re.I)
VERSION_RE = re.compile(r"\b(\d\.\d\.\d)\b")
ERROR_CODE_RE = re.compile(r"\b([A-Z]{2,6}[-_]?\d{2,6})\b")
```

机型从正文抠，抠不到退回快照字段（`agents.py:199-201`）；版本同理（`agents.py:202`）；功能模块不走正则，走本体 `INVOLVES_MODULE` 边（`agents.py:204-208`），问题类别取快照里的或现场跑一次分类（`agents.py:203`）。影响范围是一张六级词表：所有 / 全部 / 全班 / 多个学生 / 部分 / 个别 / 只有我（`agents.py:210-213`），命中第一个就记下来。复现步骤找「步骤/复现/操作/点开/点击/打开」六个标记里最先出现的那个，往后截 120 字（`agents.py:215-220`）。

`missing_fields` 只检查三项：设备型号、APP 版本、复现步骤（`agents.py:230-234`）。置信度是个二元值：机型或版本有一个就 0.6，都没有 0.45（`agents.py:235`）。它衡量的是「字段抽全了没有」，不是「抽对了没有」。

**RecommendAgent（stage=recommend，`agents.py:433-473`）**

这是唯一一个在进 Harness 之前先自己检索一遍的 Agent：`get_retriever().retrieve(...)`（`agents.py:440-444`），query 由标题 + 问题类别中文名 + 症状拼成，结果塞进 `ctx.payload["retrieval"]`（`agents.py:445`）。检索走三路：业务文档、历史案例、用户补充（`agent_service/app/retrieval.py:413-426`），返回 `evidence`（最多 rerank_n 条，snippet 截 220 字，`retrieval.py:84`）和 `graph_context`。

启发式的三种模板由 `KNOWN_ISSUES` 决定（`agents.py:254-276`）：`upgrade_guide` 给三步升级指引；`clear_cache` 给两步清缓存；其余一律 `generic_triage`，按模块排查 + 补信息 + 登记版本回归。置信度公式是 `min(0.95, classification.confidence * 0.9 + 0.05 if evidence)`（`agents.py:277`）——分类越不确定，方案越不确定；有证据才加 0.05。没有证据时 `needs_human` 一定为真（`agents.py:278`），理由写「缺少知识库证据」（`agents.py:285`）。

模型返回后 `_pick` 合并，`steps` 过一遍 `_normalize_steps` 拍平成 `{step,action,owner}` 三元组（`agents.py:630-645`），拍不出来就用启发式的三步（`agents.py:465`）。`evidence` 和 `graph_context` 用 `setdefault` 兜底（`agents.py:463-464`）——证据只能来自检索，模型造不出来，这两个字段必须以检索结果为准。

**TalkTrackAgent（stage=talktrack，`agents.py:476-502`）**

四套话术按 `pattern` 和 `needs_human` 选（`agents.py:297-318`）：`upgrade_guide` 走「已知问题 + 升级指引」，`clear_cache` 走「清缓存 + 收集信息」，`needs_human` 走「先收信息再排查」，其余走「结论先行」。每套都带 `tone` 标签（安抚 + 明确动作 / 稳妥 + 收集信息 / 专业 + 结论先行）。

模型输出常把话术再包一层（`{talk_track: {segments: [...]}}`），所以 `agents.py:493-501` 做了一次形状归一：如果是 dict，就把 `segments[].text` 拼成字符串；拼不出来就取内层 `talk_track`。这是纵深防御——`ai_talk_track` 是 TEXT 列，塞 dict 会直接 `sqlite3.ProgrammingError`（`AGENTS.md` 3.8 记过这个坑）。

这个 Agent 的 confidence 是写死的 0.8（`agents.py:502`），不读模型也不读启发式。原因第 3 节讲。

**DepositAgent（stage=closure，`agents.py:505-570`）**

五个里唯一完全不碰 LLM 的：不调 `_run_harness`，`mode="deterministic"`、`confidence=1.0`。它把已确认解决的工单渲染成一篇 `history_case` 知识文档（`agents.py:517-529`），标题加 `[历史经验]` 前缀（`agents.py:543`），`quality` 按是否被采纳给 1.0 / 0.7（`agents.py:552`）。

去重靠 `source_ticket_no`：同一张工单已经沉淀过就直接返回 `deposited: False`（`agents.py:531-540`）。切片是 500 字窗口、50 字重叠（`agents.py:648-656`），切完写 `KnowledgeChunk`，最后 `get_retriever().store.ensure(ctx.db, force=True)` 强制重建向量索引（`agents.py:559`）——不 force 的话，新沉淀的案例要等下一次全量刷新才进检索，闭环就慢了半拍。

**judge_closure（`agents.py:574-587`）**

不是 Agent，是关单链路开跑前的判定函数。正负词表计票：`pos_hits > neg_hits` 判已解决（confidence 0.75，next=deposit）；有负向词判未解决（0.7，next=talktrack）；都没有返回 `resolved=None`（0.45，next=talktrack）。结果写进 `payload["verdict"]`（`runtime.py:297`），再由 `chain_key()` 决定走 `closure_resolved` 还是 `closure_unresolved`（`graph.py:112-117`）。

## 3. 一条真实调用链

用 `_写作规范.md` 第 4.1 节那张单（`WO202611270431`，升级到 3.2 后连不上 WiFi）走一遍，每一步都能对上日志。

**入口：事件 → 阶段分发**

`runtime.py:273` 按工单状态选链路（`processing` → `recommend`），`chain_plan()` 给出 `[classify, extract, recommend, talktrack] + [writeback]`（`graph.py:63`、`graph.py:120-127`）。注意这条链只有四个 Agent 阶段，第五个 `deposit` 只在 `closure_resolved` 链上出现（`graph.py:64`）——所以实测数据里只有四行耗时。

**classify（26893 ms，置信度 0.28）**

1. `runtime.py:375-382` 组 `AgentContext`，`get_agent("classify")` 拿到 `ClassifyAgent`；
2. `agents.py:389` 先算启发式放进 `ctx.payload["heuristic_classification"]`；
3. `agents.py:390-395` 进 Harness，system = 本体可选值 + routing 技能目录 + 任务描述；
4. `harness.py:180` 第一轮 `llm.chat` 拿到的 `tool_calls` 指向 `vector_search`（查相似工单）或 `graph_query`（查 `update_failed` 的模块边）；
5. `harness.py:241` 执行工具，`harness.py:268-275` 回灌，`continue`；
6. 第二轮起模型要么继续查，要么直接给 JSON；`harness.py:278` 抠出 data，`mode="live"`；
7. `agents.py:396` 用启发式补齐缺失字段，`agents.py:402` 把模型给的 0.28 原样透出。

这一单模型给的是 `problem_type=update_failed`、`business_line=""`。启发式**给不出** `update_failed`——`PROBLEM_KEYWORDS` 里根本没有这一类（`agents.py:33-44`），十个 key 里有 `sync_fail`、没有 `battery_drain` / `update_failed`。也就是说 0.28 这个值只能来自模型。

**extract（23660 ms，置信度 0.28）**

`agents.py:412` 先算 `extract_heuristic`，`agents.py:413-421` 带着 `{"classification": ...}` 进 Harness。模型在这一步通常会补一次 `vector_search` 或直接输出结构化字段。`agents.py:422` 的 `_pick` 用启发式兜住模型没给的键，`agents.py:428` 的 confidence 取 `data.confidence`（模型没给时 0.4）。

这里的 0.28 和 classify 的 0.28 数值一样、来源不同：一个是「我对分类有多确定」，一个是「这些字段抽全了没有」。代码不区分语义，只做 0~1 夹取（`agents.py:606-610` 只对 classification 做，extraction 走 `_pick` 原样透传）。

**recommend（34805 ms，置信度 0.40）**

1. `agents.py:440-445` 先自己跑三路检索（业务文档 / 历史案例 / 用户补充，`retrieval.py:413-426`），这一单三路都没命中，`evidence` 是空数组，结果落进 `payload["retrieval"]`；
2. `agents.py:446` 算 `recommend_heuristic`，这一单因为 `update_failed` 不在 `KNOWN_ISSUES` 里（`common/ontology.py:155-171` 只有三类），走 `generic_triage`；
3. `agents.py:447-461` 进 Harness，`previous` 里塞 `classification + extraction + evidence + graph_context`；
4. 模型看到空 evidence，在循环里自己再调工具补证（`harness.py:218-276`），补完仍无命中，最终 JSON 的 reasoning 写的是「三路检索均无可用处置证据，置信度上限 0.45，已转人工」，confidence 给 0.40。这一阶段 34805 ms，是全链最慢的一段，多出来的时间就是这几次工具往返；
5. `agents.py:462-465` 合并 + 步骤归一，`agents.py:471` 透出 0.40。

如果这一步 LLM 不可用，走启发式的话置信度是 `0.28 * 0.9 = 0.25`（`agents.py:277`），`needs_human` 因为 `not evidence` 一定为真（`agents.py:278`）。0.40 与 0.25 的差不是「模型更准」，是两条路径的公式不同。

**talktrack（11366 ms，置信度 0.80）**

`agents.py:483` 算话术，`agents.py:484-489` 进 Harness（system 是 talktrack 技能 + 「不承诺无法兑现的时限」）。这一阶段最快，因为不需要检索，模型基本一轮就出结果。`agents.py:502` 把 confidence 固定成 0.8——话术的「确定性」衡量的是语气对不对、动作清不清楚，不依赖证据，所以不该跟着 recommend 的 0.40 走。

**写回**

`runtime.py:406-423` 把 `data / mode / confidence / trace` 一起写进 `AgentStep.output`；`writeback.py:100` 取 `recommendation.confidence` 作为 `ticket.ai_confidence`，所以工单卡片上显示的是 **0.40**，不是四个阶段里最高的 0.80。

四个阶段的耗时合计 96.8 秒、60669 tokens。confidence 从 0.28 一路「变」到 0.80，本质是四个不同问题被贴了同一个字段名：分类确定性、字段完整度、证据充分度、话术确定性。看板上把它们并排画成折线，会读出一条并不存在的「模型越来越自信」。

## 4. 设计决策与反事实

| 决策 | 代码位置 | 不这么做会怎样（具体故障形态） |
|---|---|---|
| 工具异常转成 observation，不向上抛 | `harness.py:94-96` | 一次 SQL 超时 → `StageFailed` → DLQ → 工单 `ai_status` 卡 `processing`，前端转圈到超时；本来模型换个工具就能救 |
| 超时包整个循环，不是单轮 | `harness.py:154` | 单轮各给 120 秒，6 轮最坏 12 分钟；一条链路四个阶段就是 48 分钟，大屏 P95 直接失去意义 |
| 同步工具与 `llm.chat` 都进线程池 | `harness.py:93`、`harness.py:180` | 一次 20 秒的 LLM 调用阻塞事件循环，`HM_AGENT_CONCURRENCY=4` 退化成串行，四张工单排队 |
| 每个 Agent 先算启发式，作为 fallback 传入 | `agents.py:389`、`agents.py:455`、`agents.py:483` | LLM 熔断时 data 为空，卡片只剩标题和工单号；业务侧看到「AI 没反应」，实际是网关挂了 |
| 技能只给一句话，正文靠工具取 | `skills.py:99-108`、`tools.py:68-71` | 五个技能正文全进 system prompt，三轮工具调用重复计费三轮，prompt 从 2k 涨到 8k，首 token 延迟翻倍 |
| 工具结果截 4000 字 | `harness.py:273` | 五条检索各 2000 字正文一次回灌，单条 observation 上万字，下一轮直接顶到上下文上限 |
| 四个阶段各自定义 confidence 语义 | `agents.py:402`、`agents.py:471`、`agents.py:502` | 用一个全局阈值判转人工，talktrack 永远不达标（它不该被证据约束），recommend 永远超标（它最该被约束） |
| DepositAgent 完全不碰模型 | `agents.py:511-570` | 让模型改写「已确认的处理结论」，等于让模型二次创作事实；沉淀进知识库的错误结论会被下一单当证据引用 |
| 模型输出与启发式合并，而不是全盘信任 | `agents.py:621-627` | 模型少给一个 `steps` 键，前端方案区就空着；多给一个自创 code，写库后前端 label 显示成英文 code |
| 关单判定用正负词表，不用模型 | `agents.py:574-587` | 每次关单多一次 LLM 调用（约 20 秒），而这件事只需要判断「结案描述里有没有解决动作」 |

## 5. 坑与陷阱

**坑 1：`max-rounds` 分支是死代码**

现象：任何一次跑到第 6 轮都没收尾的运行，`trace.degrade_reason` 一定是 `max-rounds`，且 `data` 是空 dict。

根因：`result.data` 只在 `harness.py:281` 赋值，而那个分支立刻 return（`harness.py:285`）。循环体里 `continue` 之前从不写 `result.data`，所以走到 `harness.py:288` 时它必然为空，`if result.data` 永远不成立。

修法：把每轮 `extract_json(res.text)` 的结果先记进 `result.data`，或者把 `_degrade` 的第二个参数改成调用方传进来的 fallback。后者更彻底——现在这条路径连兜底数据都丢了。

怎么防复发：这条分支没有任何测试覆盖（`tests/` 里搜 `harness` 只有 smoke 的 status 断言）。加一条「mock LLM 永远返回 tool_calls」的单测，断言 `degraded=True` 且 `data` 非空，就能钉住。

**坑 2：轮内失败会丢 fallback**

现象：网关偶发 500 时，`mode=heuristic` 但 `data` 是空的。

根因：`harness.py:216` 的 `_degrade(result, None, ...)` 传了 `None`。超时（158）和异常（162）都传了 fallback，唯独这一处没传。

实际没炸，是因为 Agent 侧的 `_pick` / `_normalize_classification` 会用启发式补（`agents.py:396`、`agents.py:422`）。但这属于「两层兜底互相掩护」，改任何一层都会露馅。

修法：把 `_loop` 的签名加上 fallback，或者在 `_run` 里捕获后统一重试一次 `_degrade(result, fallback, ...)`。

**坑 3：`payload[:4000]` 会把 JSON 切成半个**

现象：模型看完 `read_knowledge_doc` 的结果后，下一轮开始胡乱引用不存在的字段。

根因：`harness.py:254` 先 `json.dumps`，再 `harness.py:273` 截 4000 字符。`read_knowledge_doc` 自己已经返回 `content[:4000]`（`tools.py:86`），加上 `title` / `doc_type` 和 JSON 包装，必然超过 4000，切点在字符串中间，模型收到的是不闭合的 JSON。

修法：截断放在 `json.dumps` 之前，对字段值截断；或者给 `read_knowledge_doc` 的 content 降到 3000，留出包装余量。

**坑 4：`DEVICE_RE` 没有词边界，X10 被认成 X1**

现象：全降级时，`hm-pad X10` 的工单抽出来的 `device_model` 是 `hm_pad_x1`。

根因：`agents.py:57` 的模式是 `hm[ _-]?pad[ _-]?(?:x1|x2|pro)`，`x1` 后面没有 `\b`，`x10` 的前两个字符就能匹配。更糟的是 `agents.py:199-201` 优先取正则结果，覆盖快照里的真实字段值——本该是「正则失败退快照」，实际变成「正则误判盖真值」。

修法：三条正则都加边界，`(?:x1|x2|pro)\b`；并且把优先级反过来，快照里有值就用快照。

**坑 5：`sync_fail` 与 `sync_failed` 不是同一个 code**

现象：降级运行时，`ticket.ai_problem_type` 出现 `sync_fail`，前端标签显示成英文 code。

根因：`agents.py:38` 的词表 key 是 `sync_fail`，本体里的 code 是 `sync_failed`（`common/ontology.py:76`）。`name_of("sync_fail")` 返回 None，所以少了 +2 的中文名加成，`business_lines_for("sync_fail")` 也查不到 `APPEARS_IN` 边。更关键的是 `_normalize_classification` 以 `out = dict(fallback)` 开头（`agents.py:591`），fallback 里的非法 code 从来没被校验，直接透传到写库（`writeback.py:99`）。

修法：词表 key 改成 `sync_failed`；在 `_normalize_classification` 里对 fallback 也做一次合法性过滤，不在 `STATIC_ENTITIES` 里的 code 置空。

**坑 6：`auto_load` 与 `tool_schema` 是死代码**

现象：读 `skills.py` 会以为「降级时会按关键词自动挑 1~2 条技能正文塞进 prompt」，实际跑起来没有。

根因：`skills.py:82-97` 的 `auto_load` 和 `skills.py:110-122` 的 `tool_schema` 全仓库没有调用点（grep 只命中定义本身）。`load_skill` 的 schema 是在 `tools.py:128-133` 另写的一份，跟 `skill registry` 的这份重复。

这不是 bug，是「预留接口没接线」。写文档时不该把它讲成已实现能力——`skills.py:4` 的模块 docstring 就是这么写的，容易误导。

**坑 7：`AgentStep.model` 恒为空**

现象：`agent_steps` 表里 `model` 列全是空串。

根因：`runtime.py:418` 读的是 `(output.trace or {}).get("model")`，而 `HarnessResult.trace()` 输出的七个键里没有 `model`（`harness.py:55-64`）。真实模型名在 `LLMResult.model` 里（`common/llm.py:32`），但它只在 `res` 上，没进 trace。

这跟 `_写作规范.md` 4.5 记的 `ticket.ai_model` 恒空是同一个病根：想读模型名的地方读了一个不存在的键。

修法：在 `harness.py:189-197` 的 step 里带上 `"model": res.model`，或让 `trace()` 增加 `model` 键。

**坑 8：技能缓存的单例边界**

现象：分容器部署（`HM_AGENT_EMBEDDED=false`）时，后台点了「发布」，下一单用的还是旧正文，最多等 2 秒。

根因：`get_skill_registry()` 是进程内单例（`skills.py:134-141`），后端 `invalidate()`（`backend/app/api/routers/skills.py:215` 等）清的是自己进程的那份缓存。

这是设计取舍，不是缺陷，但要知道边界：TTL 2 秒是「跨进程生效」的唯一机制，调大它就会让「发布即生效」变成一句空话。

## 6. 与其他册的关系

**上游**：`01-数据契约层-common.md` 提供 `common/llm.py`（`chat` / `extract_json` / 熔断）、`common/ontology.py`（`STATIC_ENTITIES` / `KNOWN_ISSUES` / `name_of`）、`common/models.py`（`Skill` / `KnowledgeDoc` / `KnowledgeChunk`）。改本体词表会同时影响分类准确率和推荐模板选择。

**同级**：`03-Agent编排-runtime.md` 负责「什么时候调哪个 Agent」，本册负责「Agent 内部怎么跑」。两册的交点在 `AgentContext`（`runtime.py:375-382` 组装，`agents.py:65-76` 消费）和 `payload` 的键名约定（`runtime.py:390-401`）。

**下游**：`05-检索与图谱-rag.md` 是 `vector_search` / `graph_query` / `retrieve()` 的实现方，本册只讲怎么用。`06-前端-frontend.md` 消费 `AgentStep.output.trace` 渲染「降级」角标，读的就是 `harness.py:55-64` 那七个键。

**改这里会波及**：加工具只动 `tools.py` 的 `build_tools()`，加 Agent 要同时改 `AGENT_CLASSES`（`agents.py:659-665`）、`graph.py` 的 `GRAPH_SPEC`、以及 `common/ai_contract.py` 的名字表，漏一处链路静默断掉。

## 7. 自测 10 问

1. `asyncio.wait_for` 包的是 `_loop` 还是单轮 `llm.chat`？这个选择在什么场景下会咬人？
2. 工具抛异常时，模型看到的是什么？为什么不能让异常向上抛？
3. `_degrade` 有四个调用点，哪一个没传 fallback？为什么实际没炸？
4. `max-rounds` 分支为什么永远不会命中 `if result.data`？
5. 六个工具里，哪一个的返回值没有任何代码消费？它存在的意义是什么？
6. `vector_search` 的 snippet 为什么只回 400 字，而 `read_knowledge_doc` 回 4000 字？
7. 技能正文为什么不直接放进 system prompt？算一下五个技能全塞进去、三轮工具调用会多花多少 prompt。
8. `ClassifyAgent` 的启发式为什么给不出 `update_failed`？
9. 同一张单上 0.28 / 0.28 / 0.40 / 0.80 四个置信度分别衡量什么？写回工单的是哪一个？
10. `DepositAgent` 为什么敢完全不用模型？它的幂等靠什么字段？
