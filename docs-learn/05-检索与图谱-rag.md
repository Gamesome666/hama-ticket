# 05 检索与图谱：AI 说的每句话，证据从哪来

## 0. 这一册要解决的问题

五个 Agent 里只有 `recommend` 真的去"找资料"，其余靠模型读文本。所以"AI 说得对不对"这件事，物理基础全压在这一层。一次检索调用返回三样东西：

```
{"evidence": [5 条], "graph_context": {modules/versions/patterns/sibling_problems}, "stats": {...}}
```

`evidence` 进 prompt，模型给的每一步方案都要能在里面找到依据（`agents.py:459`）。`graph_context` 是本体两跳子图，回答"这类问题一般涉及哪些模块、哪些版本、历史上用什么方案"。

三个必须回答的问题：三路权重凭什么 0.2 / 0.5 / 0.3？精排为什么非要拆成 180s 和 12s 两个预算？一张"升级到 3.2 后连不上 WiFi"的工单，凭什么检索出《OTA 升级失败排查》又判定它不可用？

覆盖 1343 行：`agent_service/app/retrieval.py`（528）、`vector_store.py`（327）、`graphrag.py`（488）。

---

## 1. 核心概念表

| 术语 | 一句话解释 | 代码位置 |
|---|---|---|
| 三路召回 | business_doc / user_supplement / history_case，同一句 query 打三次 | `retrieval.py:413-426` |
| Candidate | 候选切片的内存态，带 route/semantic/lexical/weighted/ce | `retrieval.py:63-86` |
| weighted_raw | 第一层分：路线权重×语义×0.7 + 词面×0.2 + 质量×0.06 + 图加成 | `retrieval.py:100-110` |
| weighted_ceiling | 该路线理论满分，用于把 raw 归一化到 0–1 | `retrieval.py:113-121` |
| 精排（CE） | cross-encoder 把 (query, 候选) 成对打分 | `retrieval.py:304-347` |
| 双预算 | 加载 180s、推理 12s，两个独立 timeout | `retrieval.py:230-255`、`config.py:61-73` |
| VectorEntry | 一个切片的只读视图（含 title/text/quality/vector） | `vector_store.py:26-40` |
| 双后端 | 内存矩阵 / Milvus，接口一致，按配置选 | `vector_store.py:323-327` |
| 本体 | 6 类实体、5 类关系的静态定义 + 库内实例 | `ontology.py:33-48` |
| neighbors | 逐跳扫关系表做多跳展开 | `graphrag.py:160-210` |
| context_for | 两跳子图按实体类型分桶 | `graphrag.py:212-246` |
| graph_bonus | 业务线命中候选 tags 时 +0.05 | `retrieval.py:432` |

---

## 2. 代码走读

### 2.1 入口：query 怎么拼

```python
# agents.py:440-444
retrieval = get_retriever().retrieve(
    ctx.db,
    {**ctx.snapshot, **classification},
    query=f"{ctx.snapshot.get('title','')} {classification.get('problem_type_label','')} {extraction.get('symptom','')}",
)
```

三段空格拼接：工单标题原文 + 分类给的中文类别名（`name_of()` 翻译，`agents.py:617`）+ 提取出的症状。

`device_model`、`app_version`、`error_code` **不进 query**。它们只出现在第三路候选的正文里（2.3）。后果很直接：召回阶段（向量相似度）完全看不到"hm-pad X10""3.2.0"，机型和版本只影响精排输入与图上下文。第 3 段那张工单会吃到这个后果。

`query` 传空时 `retrieve` 自己兜底拼 标题+正文+类别名（`retrieval.py:399-409`），只在脚本直调时生效。

### 2.2 三路召回

```python
# retrieval.py:413-426
for entry, score in self.store.search(query, top_k=top_k, doc_types={"business_doc"}, db=db):
    candidates.append(self._from_entry("business_doc", entry, score))
for entry, score in self.store.search(
    query, top_k=top_k, doc_types={"history_case"}, business_line=snapshot.get("business_line", ""), db=db
):
    candidates.append(self._from_entry("history_case", entry, score))
for cand in self._user_docs(snapshot):
    candidates.append(cand)
```

前两路走 `store.search`，`score` 是余弦相似度，`_from_entry` 塞进 `Candidate.semantic`，`source_id` 拼成 `doc:{doc_id}#{chunk_id}`（`retrieval.py:509-518`）。第三路**不查库**，`_user_docs` 把工单结构化字段拼成文本，硬编码 `semantic=1.0, quality=1.0`（`retrieval.py:383-384`，注释原话「用户自述天然最相关」）——它本来就是本次故障本身，不需要被"检索"。

`store.search` 内部（`vector_store.py:113-144`）：embedding 与归一化矩阵做点积（`129-131`），`argsort` 降序，`doc_type` 过滤在打分之后（`136-137`），命中业务线再 +0.05（`139-140`）。

### 2.3 第三路进什么字段

```python
# retrieval.py:362-375
extra = snapshot.get("extra_info") or {}
fields = {
    "设备型号": snapshot.get("device_model") or extra.get("device_model"),
    "系统版本": extra.get("os_version"),
    "APP版本": snapshot.get("app_version") or extra.get("app_version"),
    "功能模块": snapshot.get("function_module") or extra.get("function_module"),
    "报错码": extra.get("error_code"),
    "复现步骤": extra.get("reproduce_step"),
    "影响范围": extra.get("affected_scope") or snapshot.get("affected_scope"),
}
```

空字段直接不出现，拼成 `"设备型号：hm-pad X10；APP版本：3.2.0"`，`source_id = ticket:{ticket_no}`。注意「系统版本」读的是 `extra_info.os_version`，主表 `app_version` 落在「APP版本」这一栏——字段名不统一，录单时照准。

### 2.4 第一层分数

```python
# retrieval.py:100-121
def weighted_raw(route, semantic, lexical, quality, graph_bonus=0.0, weights=None):
    w = (weights or settings.rag_weights).get(route, 0.3)
    return w * semantic * 0.7 + lexical * 0.2 + quality * 0.06 + graph_bonus

def weighted_ceiling(route, weights=None):
    w = (weights or settings.rag_weights).get(route, 0.3)
    return w * 0.7 + 0.2 + 0.06 + 0.05

def weighted_normalized(raw, route, weights=None):
    return max(0.0, min(1.0, raw / (weighted_ceiling(route, weights) or 1.0)))
```

- `semantic`：向量余弦，乘 0.7，主项。
- `lexical`：`交集/query 长度`（`retrieval.py:93-97`），分词是 `[a-zA-Z0-9_]+|[\u4e00-\u9fa5]{2,4}`（`retrieval.py:36`），中文按 2–4 字切块，"升级""WiFi""连接失败"都能命中。
- `quality`：种子数据 business_doc 给 1.0、history_case 给 0.9（`seed.py:674`），乘 0.06 后两者只差 0.006。
- `graph_bonus`：`0.05 if (bl and bl in (cand.tags or [])) else 0.0`（`retrieval.py:432`），`bl` 是工单自己的业务线，文档 tags 是 `["种子知识", business_line]`（`seed.py:673`）。业务线对得上 +0.05，工单没填业务线就是 0。

三路权重写死在 `config.py:94-99`：`business_doc 0.2 / user_supplement 0.5 / history_case 0.3`。于是天花板完全不同：

| 路线 | w | ceiling | 含义 |
|---|---|---|---|
| business_doc | 0.2 | 0.45 | 权威，但只占 45% 表达空间 |
| user_supplement | 0.5 | 0.66 | 本次故障自述，最高 |
| history_case | 0.3 | 0.52 | 实践过，居中 |

代入验证：`logs/ab_ce.log` 里那条 `user_supplement score=0.41` = `0.5×1.0×0.7 + 0×0.2 + 1.0×0.06`。`lexical=0`，因为自述那行是字段拼串，和 query 没有 2–4 字交集。

### 2.5 归一化之后才和第二层混合

```python
# retrieval.py:471-481
if scores is not None and len(scores) == len(subset):
    ce_w = float(getattr(settings, "rag_rerank_ce_weight", 0.65))
    for cand, ce in zip(subset, scores):
        cand.ce = float(ce)
        cand.scored = ce_w * cand.ce + float(
            getattr(settings, "rag_rerank_weighted_weight", 0.35)
        ) * cand.weighted
    ranked = subset
    rerank_info["provider"] = "cross-encoder"
```

混的是 `cand.weighted`（归一化值，`retrieval.py:437`）而不是 raw。三路 ceiling 不同（0.45 / 0.66 / 0.52），直接拿 raw 混等于用权重差再惩罚一次文档。

`logs/check_retrieval_ce.log` 里有一堂实测算术课（5 条 business_doc 候选，ceiling 全为 0.45）：

- 1 号：raw 0.2042 → norm 0.4538 → CE 0.9872 → 混合 0.8005
- 3 号（升级失败那篇）：raw 0.1940 → norm 0.4311 → CE 0.0504 → 混合 0.1837

纯加权时 1 号与 3 号只差 0.0102，5 条 spread 仅 0.0156；开精排后 3 号被压到 0.0504，spread 拉到 0.9815，**放大 62.9 倍**。这就是精排的全部价值：加权分只能给个粗顺序，跨不过"词面像、处置前提不同"这个坑。

### 2.6 精排的双预算

```python
# retrieval.py:327-334
scores = _ce_pool().submit(_ce_predict, pairs, model_name).result(timeout=timeout)
# 超时分支：
_ce_mark_failed(key, "timeout")
_warn_once(f"ce-timeout:{model_name}", f"精排推理超时（>{timeout:.0f}s），本进程回退纯加权精排")
```

`timeout` 默认 `settings.rerank_timeout_seconds = 12.0`（`config.py:61-73`，注释「单次精排推理硬超时」）。加载走另一条路：`_ce_prepare()` 用 `_ce_load_timeout()` 的 180s（`retrieval.py:230-255`）。

`retrieval.py:235-255` 的 docstring 把历史事故写死了：旧实现把加载和推理塞进同一个 timeout，而那个 timeout 是 12s；`bge-reranker-v2-m3` 权重 2.3 GB，冷盘 + CUDA 初始化实测 13.6s（`retrieval.py:230-232` 注释原话），13.6 > 12，冷启第一个请求必撞 12s → 判 timeout → 本进程整段回退加权，真模型一次都用不上。

`logs/server_ce.log` 的真实序列：

```
16:10:41  开始加载 bge-reranker-v2-m3
16:11:00  INFO [hm.retrieval] 本地精排就绪：…（device=cuda）   ← 加载 19s，全在 180s 预算里
16:12:34  向量库就绪：20 个切片（backend=memory）
16:13:24  WARNING [hm.retrieval] 精排推理超时（>12s），本进程回退纯加权精排
```

加载那 19s 一分没浪费，第一个推理撞了 12s。此后 `stats.rerank` 变成 `provider=weighted / fallback_reason=model-unavailable-or-failed / latency_ms=12020.9`。`latency_ms≈12020` 说明这 12s 是真花掉的，不是快速失败——一次超时把整条链的 wall time 拖长 12 秒。

### 2.7 图上下文

```python
# retrieval.py:490-494
try:
    graph_ctx = self.graph.context_for(db, snapshot.get("business_line", ""), snapshot.get("problem_type", ""))
except Exception as exc:  # 图不可用不阻塞推荐
    log.warning("图谱上下文获取失败：%s", exc)
    graph_ctx = {}
```

```python
# graphrag.py:216-230
sub = self.neighbors(db, [c for c in (business_line, problem_type) if c], depth=2)
for edge in sub["edges"]:
    other = edge["target"] if edge["source"] == problem_type else edge["source"]
    node = by_code.get(other)
    bucket = {"function_module": modules, "app_version": versions,
              "solution_pattern": patterns, "business_line": lines}.get(node.type_code)
    if bucket is not None and node.name not in bucket:
        bucket.append(node.name)
```

起点是「业务线 + 问题类别」两个 code，两跳展开，对端按 `type_code` 进四个桶，再收 `problem_category` 邻居做 `sibling_problems`，只留 6 个（`graphrag.py:231-243`）。桶里装的是**中文名**，Agent 拿到「OTA 升级」「转产研人工排查」这类可直接写进方案的说法，不是 `ota` / `manual_repair` 这种 code。

### 2.8 双后端

`vector_store.py:168-177` 的 docstring 是这层最完整的设计说明，三条照抄：Milvus 只存 `id + vector`，元数据回查关系库——「一份真相，避免『改了 MySQL 忘了改 Milvus』的经典事故」；`(count, max_id)` 变了才全量重建——「确定性优先于增量复杂度」；连不上降级回内存。

接口层面：`ensure()` 按签名决定是否重建（`vector_store.py:100-110`）、`add_document()` flush 后把签名置 None 再 `force=True` 重建（`147-152`）、没有单独的删除接口——删文档靠 `_db_signature` 的 count/max_id 变化触发全量重建（`72-76`）。Milvus 路径同理：`drop_collection` → insert `[{"id":..., "vector":...}]` → flush（`216-240`），日志「Milvus 已重建：N 条切片（dim=512）」。

`search` 走 Milvus 时 `limit=max(top_k*3, top_k)` 取 id，再按 `by_id` 回查本地 entries 过滤 `doc_type` 与业务线加成（`243-288`）。元数据永远来自关系库那一份。

### 2.9 本体怎么变成图

6 类实体（`ontology.py:33-40`）、5 类关系 `APPEARS_IN / INVOLVES_MODULE / OCCURS_ON / VERSION_RELATED / SOLVED_BY`（`ontology.py:42-48`）。落库后由 `sync_mirror` MERGE 进 Neo4j，日志一行就是结果：「Neo4j 镜像同步完成：39 实体 / 48 关系」（`graphrag.py:106`）。

它的 docstring（`graphrag.py:65-70`）记着一个真 bug：「早期版本直接把 id 当 code 传，结果是『实体全有、关系全 0』，看起来同步成功其实是静默丢边」。修法是先建 `code_by_id`（`76` 行），关系写入时映射回 code 再 `MATCH`（`90-102`）。

真相源始终是关系库账本，Neo4j 只是镜像：`neighbors` 开头就 `maybe_sync_mirror`（`graphrag.py:166`），`stats` 把账本数量和镜像规模分开报（`graphrag.py:455-478` docstring 原话：「之前直接把账本数字报成 backend=neo4j 的规模，镜像空着也显示 38/47，属于自欺」）。`HM_NEO4J_URI` 为空时 `backend="sqlite"`（`graphrag.py:34-41`），查询逻辑一行不改，只是不灌镜像。

---

## 3. 一条真实调用链：WO202611270431

```
标题：升级到3.2后连不上家里WiFi
内容：孩子用的学习机昨天自动升级到3.2版本，今天早上开机后一直显示WiFi连接失败，
      家里其他设备都正常。重启过机器也不行，孩子明天要上课，急！
机型：hm-pad X10   版本：3.2.0
```

结局：五条证据全不可用，落库 `ai_problem_type=update_failed`、`ai_business_line` 空、`ai_confidence=0.4`、`ai_need_human=true`。

**① 分类给出 update_failed。** `PROBLEM_KEYWORDS` 里没有任何 WiFi / 网络 / 连不上 的词（`agents.py:33-44`），关键词一条不命中，`classify_heuristic` 本该返回空类别（`agents.py:147-156`）。模型这一轮给了 `update_failed`（正文"自动升级到 3.2"命中了升级语境），置信度 0.28。`_classify_output` 校正 code 并补中文名（`agents.py:601-617`）。

**② query 被类别名污染。** `agents.py:443` 拼出来的是 `升级到3.2后连不上家里WiFi 升级失败 <symptom>`。"升级失败"四个字是分类结果注入的，用户从没这么说——他说的是"升级完成后连不上网"。这四个字从此成了整条检索链的主语。

**③ 命中《OTA 升级失败排查》。** 那篇文档 `problem_type=update_failed`，正文含「网络中断导致包校验失败（错误码 OTA-102）」「清理空间、插电、连 Wi-Fi 重试」（`seed.py:321-338`）。query 里「升级」「失败」「WiFi」三个词块与正文高度重合，语义余弦也高——它是全库唯一讲"升级"的文档。切片 500 字/50 重叠（`seed.py:643-655`），这篇 150 字，只有 1 个切片，`snippet` 就是全篇。

**④ 第二路拿不到加成。** `history_case` 传的 `business_line` 是空串（`retrieval.py:419`）→ `vector_store.py:139` 短路，+0.05 没有；`graph_bonus` 同样因 `bl` 为空得 0（`retrieval.py:432`）。历史案例种子 5 条是闪退/OCR/卡顿/记录丢失/支付（`seed.py:341-372`），最接近的一张叫「X1 冷启动闪退（已升级解决）」，和本单唯一共同词就是"升级"。

**⑤ 第三路只有一行自述。** 「设备型号：hm-pad X10；APP版本：3.2.0」→ raw 0.41，有信息量但没有处置步骤。

**⑥ 精排按下去，但名额已经用掉。** `check_retrieval_ce.log` 里同一篇文档 CE 只有 0.0504，混合后 0.1837 掉到末位；可 `rerank_n=5`（`config.py:94-99`），候选池就这么大，它仍然留在返回的 5 条里。撞过 12s 超时连这一步都没有，纯加权下它和第一名只差 0.0102，稳定进前列。

**⑦ 模型判定不可用并给了理由。** 那篇文档的处置前提是「升级过程失败：存储不足 / 电量低于 30% / 包校验失败 OTA-102」，步骤是「清理空间、插电、连 Wi-Fi 重试」「恢复出厂升级包」。工单事实是升级已完成、3.2 已装上、WiFi 连不上、重启无效。前提不符，三步全不适用。于是写出「知识库仅有《OTA 升级失败排查》…与本次『升级已完成、仅连通性异常』不符」。

**⑧ 图上下文也帮不上，模型点出了原因。** `context_for(db, "", "update_failed")` 的两跳结果：`modules=["OTA 升级"]`（`ontology.py:135`）、`versions=["5.5.0"]`（`ontology.py:144`，工单是 3.2.0）、`patterns=["转产研人工排查"]`（`ontology.py:151`）、`business_lines=["AI 辅导"]`（`ontology.py:125`，权重仅 0.5）、`sibling_problems` 全不相关。`function_module` 九类里没有 network / wifi（`ontology.py:81-91`），`problem_category` 十类里没有"网络连接异常"（`ontology.py:69-80`），`device_model` 只有 X1/X2/Pro（`92-96`），`app_version` 只有 5.2.0–5.5.0（`97-102`）。所以那句「本体无『网络连接异常』问题类别与 network 模块」不是模型推理，是它读 `graph_context` 读出来的事实。

**⑨ 置信度与转人工。** `recommend_heuristic`：`round(min(0.95, cls*0.9 + (0.05 if evidence else 0)), 2)`（`agents.py:242-288`），0.28×0.9+0.05=0.302，模型给 0.4；`confidence<0.5` 落地 `needs_human=true`。技能 `solution-evidence-first` 规则 2 也写死这条线：「三路检索都没有命中 → 置信度上限 0.45，needs_human=true」（`seed.py:138-151`）。

整条链 5 阶段 96.8s、60669 tokens，`trace_id=6b810a1305dc43d38ae67d4608e739a7`。检索层没报错、没超时、五条证据齐全——**它做了正确的事，只是库里没有答案**。这是检索层最该被理解的一种失败：不崩，诚实空手，并把"为什么空手"写进了 prompt。

三路全空的极端场景：`evidence=[]`、`graph_context` 只有空桶，`recommend` 的置信度被技能规则顶到 0.45 以下，`ai_need_human=1`，`ai_summary` 里出现"三路检索均无可用处置证据"。这条路径不抛异常，是正常返回值——所以上层必须靠"evidence 为空"这个信号做判断，不能靠异常。

---

## 4. 设计决策与反事实

**4.1 business_doc 只给 0.2。** 官方文档权威，但它回答"这类问题一般怎么办"，不回答"这台机器现在怎么了"。反事实：换成 0.6 / user_supplement 0.1，第 3 段那张工单里《OTA 升级失败排查》稳坐第一，模型拿到一篇高分错误前提的文档，直接照抄"清理空间、插电重试"交差，`ai_need_human` 被判 false，客服照着念。0.2 的含义是：文档给方向，不能盖过现场事实。

**4.2 semantic 0.7、lexical 还得留 0.2。** 纯语义会把"升级失败"和"升级完成"当成同一簇；词面重合恰好能钉住"OTA-102""5.4.0"这种硬串——语义弱、词面强。反事实：`lexical` 归零，`check_retrieval_ce.log` 里 1 号与 5 号的 raw 差距从 0.0156 缩到 0.01 以内，纯加权路径（没有 CE 兜底时）排序全靠噪声。

**4.3 归一化后再和 CE 混。** 三路 ceiling 不同，直接把 raw 混 `0.65*ce+0.35*raw`，business_doc 理论最高只有 0.158，user_supplement 能到 0.231，等于用权重差再罚一次文档，4.1 的反事实后果被放大。归一化后 CE 的 0.65 才是真的 0.65。

**4.4 双预算不能合。** 合起来就是历史：13.6s 冷启撞 12s，第一个请求必超时，`_ce_mark_failed(key,"timeout")` 之后本进程永久走加权（`retrieval.py:155-164` 只对 `cache-missing` / `load-failed` 做冷却重试，`timeout` 不冷却）。可观察故障：日志有「本地精排就绪」，`stats.rerank.provider` 永远是 `weighted`。`server_ce.log` 16:11:00 和 16:13:24 两行放在一起就是这件事的完整证据——模型装好了，一次都没用上。

**4.5 Milvus 只存 id+vector。** 反事实：把 title/content 也写进 Milvus。运营改一篇文档正文，MySQL 改了、Milvus 是旧的——`_db_signature` 只看 `(count, max_id)`（`vector_store.py:72-76`），条数与最大 id 没变，`ensure` 判定"没变化"直接跳过重建。于是向量旧、标题旧、正文旧，关系库是新的。两份真相，其中一份是错的，且没人知道哪份错。

**4.6 stats 的 5 秒缓存。** `vector_store.py:291-318` docstring 原话：「Milvus 的 `count(*)` 在 Strong 一致性下约 400ms，而 `/api/agent/status` 会被大屏轮询——每次都真查会让后台每次 status 都掉进 3s 超时」。链路：大屏 → `runtime.status()`（`runtime.py:676-727`）→ `get_vector_store().stats()`（`723`）+ `get_graph_store().stats()`（`695`）→ Neo4j 那边还有 `neo4j_counts(max_age=5.0)`（`graphrag.py:126-146`，注释写"实测 p95=3000ms"）。`deploy/locustfile.py:78` 就是专打 `/api/agent/status` 的。两级 5 秒缓存是这条链能站住的前提。

**4.7 图里没有"工单"节点——这条必须钉死。** 实体只有 6 类（`ontology.py:33-40`），没有 ticket。所谓"同类别历史工单"来自两处，都不是图：`tools.py:44-66` 的 `ticket_query`（`select(Ticket)` 按 business_line / problem_type 过滤 + `order_by(id.desc()).limit()`）和 `history_case` 向量召回（`retrieval.py:418-422`）。图的职责只有一件：说清这类问题涉及哪些模块/版本/方案（`graphrag.py:213` docstring 原话）。把工单塞进图，节点数随工单量线性膨胀，答案精度一点不涨。

---

## 5. 坑与陷阱

**坑 1：一次 12s 超时，本进程此后永久纯加权。** 现象：日志有「本地精排就绪」，`stats.rerank.provider` 恒为 `weighted`，`latency_ms≈12020`。根因：`_CE_FAILED` 里记的 `"timeout"` 不在冷却重试白名单（`retrieval.py:155-164`）。修法：超时只记本次，下次重试；或给 timeout 一个指数退避窗口。防复发：`provider=weighted` 且 `fallback_reason=model-unavailable-or-failed` 直接亮大屏红灯。

**坑 2：去重 key 带 chunk，同一篇文档重复占名额。** 现象：5 条 evidence 里出现 `doc:7#0`、`doc:7#1`。根因：`key=(cand.route, cand.source_id)`（`retrieval.py:445`），而 `source_id=f"doc:{doc_id}#{chunk_id}"`（`512`）。修法：去重按 `(route, doc_id)`，或对同 doc 的后续切片打折。防复发：`stats` 加 `distinct_docs` 与 `returned` 一起看。

**坑 3：改正文不改条数，向量库不重建。** 现象：后台改了处置步骤，检索出来的 `snippet` 还是老内容。根因：签名 `(count, max_id)`（`vector_store.py:72-76`），update 不改这两个数。修法：签名带上 `max(updated_at)`，或在改文档接口里显式 `ensure(force=True)`。防复发：后台改知识库的写路径统一走 `add_document`。

**坑 4：`doc_type` 过滤在打分之后做，Milvus 路径会召回不满。** 现象：`top_k=10` 只回来 4 条 history_case。根因：先按 `limit=max(top_k*3, top_k)` 取 id 再过滤类型（`vector_store.py:243-288`），某类型占比低时 30 条候选凑不满。修法：Milvus 侧把 `doc_type` 做成标量字段走 `expr` 过滤；或 `limit` 提到 `top_k*10`。防复发：盯 `stats.by_route`（`retrieval.py:411`），长期低于 `top_k` 就报警。

**坑 5：`name_of()` 只查静态本体，自动发现的类别没中文名。** 现象：新类别能检索、能进图，prompt 里却显示 `sync_fail` 这样的 code。根因：`name_of` 只遍历 `STATIC_ENTITIES`（`ontology.py:205-210`），不查库；`discover_problem` 建的新实体（`graphrag.py:361-405`）不在静态表里。修法：`name_of` 加库查询兜底（带缓存）。防复发：测试断言"库里每个 problem_category 都能拿到中文名"。

**坑 6：分类词表与本体重名不一致。** 现象：分类给出 `sync_fail` / `download_fail` / `ui_display`，本体里是 `sync_failed`，另两个不存在。根因：`PROBLEM_KEYWORDS` 的 key 手写（`agents.py:33-44`），没和 `STATIC_ENTITIES` 对齐。`sync_fail` 会被校正回 `sync_failed`（`agents.py:601-605`），另两个校正失败 → 图上下文起点为空 → 整块返回空桶。修法：词表 key 从 `problem_category` 集合生成。防复发：断言 `set(PROBLEM_KEYWORDS) ⊆ problem_category`。

**坑 7：`context_for` 两跳分桶会把兄弟类别的模块算进来。** 现象：查 `update_failed` 的模块，混进别的类别才涉及的模块。根因：`neighbors(depth=2)` 的边集包含第二跳所有边，`context_for` 统一分桶不区分跳数（`graphrag.py:218-230`）。修法：给边标跳数，只对一跳边分桶，两跳单列 `related_modules`。

---

## 6. 与其他册的关系

- **向上（04-事件总线与编排）**：检索由 `recommend` 阶段触发，链路由 `GRAPH_SPEC` 的确定性条件边决定，检索层不碰状态机。
- **向下（06-Agent 与 Harness）**：`evidence` 与 `graph_context` 进 prompt（`agents.py:447-461`）；Harness 还允许模型主动调 `vector_search` / `graph_query` / `ticket_query` / `read_knowledge_doc` 四个工具二次检索（`tools.py:21-87`）。
- **数据层（07-知识库与本体）**：`_row_to_entry` 读 `KnowledgeDoc` / `KnowledgeChunk`（`vector_store.py:43-57`），`graphrag` 读 `OntologyEntity` / `OntologyRelation`。写入方在 07 册。
- **落库（08-回流与沉淀）**：`ai_evidence` 存的就是本册这 5 条 JSON；`ai_solution` 的每步要能在其中找到依据，检查点在 08 册。

---

## 7. 自测 10 问

1. `business_doc` 权重 0.2，它这一路理论最高分是多少？这个数为什么不能直接和 CE 的 0–1 分混？
2. 工单没填业务线时 `graph_bonus` 是多少？这个 0 分别由哪两处代码各算一遍？
3. `user_supplement` 为什么把 `semantic` 写死 1.0？代价是什么？
4. 精排加载预算和推理预算各是多少秒？用一次具体的模型体积和冷启耗时说明为什么必须分开。
5. 一次 12s 超时之后，同一进程的下一次检索走哪条路径？要重启才恢复吗？
6. Milvus 里存了什么？为什么 `stats().chunks` 和 Milvus 的 `count(*)` 会不相等？
7. `stats()` 那 5 秒缓存救的是哪个端点？调用链上还有哪一层也做了 5 秒缓存？
8. 本体有几类实体、几类关系？分别叫什么？"历史工单"属于哪一类？
9. 为什么查"同类别历史工单"不能用 `graph.neighbors()`？该用哪个工具，它底层是什么 SQL？
10. `WO202611270431` 的 query 里为什么会出现"升级失败"？如果分类给的是空类别，结局会不一样吗？
