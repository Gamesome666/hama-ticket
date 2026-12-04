# 最小实现：Harness + Agent + RAG

三个词是**嵌套**，不是并列。这是我见过最多人搞混的地方：

```
一次任务
  └─ Harness    循环、轮数上限、单轮超时、工具分发、降级
       └─ Agent  system 提示 + task 拼装 + 挑哪几个工具 + 兜底实现
            └─ RAG  一个工具：文本→向量、算相似度、排序
```

一句话各自定位：
- **RAG 是能力**（能查到东西）
- **Agent 是角色**（知道自己该干什么、查到之后怎么判断）
- **Harness 是容器**（保证这个角色不会跑飞：不会无限循环、不会卡死、不会崩）

## 跑

```powershell
python mini\mini_harness.py
```

零依赖、无网络、2 秒。输出会是 2 轮循环 + 1 次工具调用。

## 一段对应表

| 最小实现 | 本项目 | 讲什么 |
|---|---|---|
| `hash_embedding()` | `common/llm.py:249-257` | 确定性向量，md5 + 符号散列 + L2 归一 |
| `VectorIndex` | `agent_service/app/vector_store.py` | 只存 id+vector，文本元数据回查关系库 |
| `lexical_score()` | `retrieval.py` 词法通道 | 向量查不出错误码、版本号，必须字面补 |
| `hybrid_search()` | `retrieval.py:100-110` | `w*sem*0.7 + lex*0.2 + quality*0.06` |
| `ROUTE_WEIGHT` | `common/config.py:94-99` | 三路权重 0.2 / 0.5 / 0.3 |
| `Harness.run()` | `harness.py:120-309` | 循环 + 四个护栏 |
| `_call_tool()` | `harness.py:91-96` | 工具异常吸收成 `{"error"}`，不炸循环 |
| `_safe_json()` | `common/llm.py:40-69` | 括号计数取 JSON，正则做不到 |
| `TicketAgent` | `agents.py:329-372` | 四要素缺一不可 |
| `heuristic()` | `agents.py:144-323` | 每个 Agent 必须有的兜底 |
| `MockLLM` | `common/llm.py` 的 `chat()` | 换成真模型只改这一个类 |

## 换成真模型

只改 `MockLLM.chat()`，其余一行不动：

```python
async def chat(self, messages, tools=None):
    import httpx
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            "https://opencode.ai/inference/go/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {KEY}",
                     "x-opencode-session": "mini"},   # 这个头必带，否则 400
            json={"model": "deepseek-v4.1-flash", "messages": messages, "tools": tools},
        )
        msg = r.json()["choices"][0]["message"]
    return LLMResp(
        content=msg.get("content") or "",
        tool_calls=[ToolCall(tc["function"]["name"],
                             json.loads(tc["function"]["arguments"]))
                    for tc in msg.get("tool_calls") or []],
    )
```

**这就是 Harness 存在的意义**：模型可以随便换，循环、护栏、降级逻辑一行都不用动。

## 三个可以拿来改的练习

1. 把 `max_rounds` 改成 1，观察轮数耗尽后走 `heuristic` 的输出
2. 把 `search_knowledge` 里故意 `raise ValueError`，观察错误被吸收成 `{"error"}` 回灌给模型
3. 把 `ROUTE_WEIGHT` 的 `business_doc` 从 0.2 改成 0.9，观察排序怎么被"文档权威"绑架——这正是项目里权重为什么定 0.2 的原因
