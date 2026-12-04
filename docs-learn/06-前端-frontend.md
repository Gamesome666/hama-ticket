# 06-前端-frontend

> 这一册讲 `frontend/src/` 下 15 个文件、4322 行：请求层怎么封、11 个页面各自读哪个接口、AI 卡片那套"双层字段"到底长什么样，以及前端在哪些地方偷懒、在哪些地方克制。

## 0. 这一册要解决的问题

后端把工单、Agent 轨迹、本体、技能都算完了，但用户看不见。前端干的活只有三件：把 JSON 变成看得懂的界面、把人的操作变成一次 API 调用、在 AI 还在跑的时候让页面自己刷。

难的地方不在画页面，在**契约**。同一个"AI 置信度"，列表接口里叫 `ai_confidence`，详情接口的嵌套对象里叫 `ai.confidence`；同一个"需不需要转人工"，数据库列叫 `ai_need_human`，JSON 里叫 `needs_human`。写错一个层级不报错，页面只是空着——这种 bug 最难查，因为控制台干干净净。

所以这一册的重点不是"用了哪些 AntD 组件"，是**哪个字段在哪一层、写错了表现是什么**。

## 1. 核心概念表

| 术语 | 一句话解释 | 代码位置 |
|---|---|---|
| `request()` | 全站唯一的 fetch 封装，拼 `/api` 前缀、带 token、统一抛 `ApiError` | `frontend/src/api.js:34` |
| `ApiError` | 带 `status` 和 `body` 的错误类，页面 `catch (e)` 后取 `e.message` 弹 message | `frontend/src/api.js:26` |
| `qs()` | 把对象拼成 query string，跳过 `undefined/null/''` | `frontend/src/api.js:72` |
| `STATUS_META` | 工单状态 → 中文 + AntD 颜色 | `frontend/src/api.js:81` |
| `AI_STATUS_META` | `ai_status` → 中文 + 颜色 | `frontend/src/api.js:89` |
| `ai_card()` | 后端把一张工单的 AI 字段拼成嵌套 `ai` 对象的地方，前端所有 `ai.*` 都来自它 | `backend/app/services/ticket_service.py:105` |
| `ticket_detail()` | `ticket_brief()` + 详情字段 + `ai` 卡片 + `ai_latency_ms/ai_tokens` | `backend/app/services/ticket_service.py:141` |
| `ticket_brief()` | 列表用的扁平结构，`ai_*` 全平铺 | `backend/app/services/ticket_service.py:77` |
| `MENU` | 侧边栏 9 条菜单的源数组，`adminOnly` 控制是否按角色过滤 | `frontend/src/App.jsx:33` |
| HashRouter | 用 `#/path` 而不是 `/path`，因为生产环境刷新深链会 404 | `frontend/src/main.jsx:3` |
| 力导向布局 | `Graph.jsx` 自己写的 220 轮迭代：斥力 + 弹簧 + 向心 + 阻尼 | `frontend/src/pages/Graph.jsx:19` |
| 轮询守卫 | 只有 `ai.status` 在 queued/processing 时才起定时器 | `frontend/src/pages/TicketDetail.jsx:88` |

## 2. 代码走读

### 2.1 启动：四个 Provider 套在一起

`main.jsx` 只有 34 行，但它决定了顺序：主题 → 中文包 → 路由。

```jsx
// frontend/src/main.jsx:24-33
<ConfigProvider locale={zhCN} theme={theme}>
  <AntApp>
    <HashRouter>
      <App />
    </HashRouter>
  </AntApp>
</ConfigProvider>
```

`ConfigProvider` 必须在最外层，它提供的 `theme.token` 要被所有 AntD 组件读到（`main.jsx:9-22`，主色 `#2f54eb`、圆角 10、背景 `#f4f6fb`）。`locale={zhCN}` 同层传入，日期选择器和分页器才会是中文。`AntApp` 是 AntD 5 的 `App`，包住之后页面里 `message.success()` 才吃得到主题（否则走静态方法，主题断链）。`HashRouter` 在最内层，它只影响 `Routes`。

`index.html` 里没有 `antd/dist/reset.css`（`frontend/index.html:1-12`），因为 AntD 5 用 CSS-in-JS，样式随组件注入。同理 `package.json:11-18` 里没有 `babel-plugin-import`：AntD 5 的 ES 模块加 Vite tree-shaking，`import { Card } from 'antd'` 只打包 Card 相关代码。这就是本项目"按需引入"的全部做法。

### 2.2 请求层：101 行里的四件事

`api.js` 是唯一碰 `fetch` 的文件（全文只出现一次 `fetch(`，在 `api.js:38`）。

```js
// frontend/src/api.js:34-42
export async function request(method, path, body, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) }
  const token = getToken()
  if (token) headers.Authorization = `Bearer ${token}`
  const res = await fetch(`/api${path}`, { method, headers, body: ... })
```

**baseURL 靠字符串拼。** 没有 axios 实例，`path` 前硬拼 `/api`。页面里写 `/tickets`，实际请求 `/api/tickets`。这成立是因为 dev 环境 `vite.config.js:7-9` 把 `/api` 代理到 `http://127.0.0.1:8000`，生产环境后端自己托管 `dist` 同源。换域名部署这一行不用改。

**token 从 localStorage 来。** `TOKEN_KEY = 'hm_token'`（`api.js:1`），登录成功时 `setSession()` 一起写 `hm_token` 和 `hm_user`（`api.js:8-11`），读不到就返回空串，`Authorization` 头根本不加（`api.js:36-37`）。这意味 token 存在 JS 可读的位置，任何 XSS 都能拿走，前端没做额外防护，靠后端 401 兜。

**响应解析不信任 Content-Type。** 先 `res.text()` 再试 `JSON.parse`，失败就包成 `{ detail: text }`（`api.js:43-49`）。这是给 FastAPI 的 500 兜底——500 返回的是 HTML 错误页，直接 `res.json()` 抛 `SyntaxError`，用户看到"Unexpected token <"。

**401 统一踢回登录页，但放过登录接口本身。**

```js
// frontend/src/api.js:50-54
if (!res.ok) {
  if (res.status === 401 && !path.startsWith('/auth/login')) {
    clearSession()
    window.location.hash = '#/login'
  }
```

`path.startsWith('/auth/login')` 这个白名单是必须的：密码输错时后端也返 401，无脑跳转会让登录页自己刷掉自己，`Login.jsx:16` 的 `setError` 永远显示不出来。跳转写 `window.location.hash`，因为用的是 HashRouter（`main.jsx:28`），改 hash 触发路由但不整页重载。

导出函数清单（不逐个解释）：`getToken`、`setSession`、`clearSession`、`currentUser`、`request`、`api`（`get/post/patch/del`，`api.js:65-70`）、`qs`、`fmtTime`，以及三张常量表 `STATUS_META`、`AI_STATUS_META`、`ROLE_LABELS`（`api.js:81-103`）。

### 2.3 App.jsx：路由表、菜单过滤、登录态

**路由表**（`App.jsx:158-171`）11 条，最后一条是通配兜底：

| 路径 | 组件 | 备注 |
|---|---|---|
| `/login` | 重定向到 `/dashboard` | 登录后再访问登录页被踢走 |
| `/dashboard` | Dashboard | |
| `/tickets` | Tickets | |
| `/tickets/:ticketNo` | TicketDetail | 详情走子路径，不是弹窗 |
| `/knowledge` | Knowledge | 传 `user` |
| `/graph` | Graph | 不传 `user`，纯只读 |
| `/ontology` | Ontology | 传 `user` |
| `/skills` | Skills | 传 `user` |
| `/duty` | Duty | 传 `user` |
| `/routing` | Routing | 传 `user`（页面没用） |
| `/users` | Users | 传 `user` |

`Graph` 是唯一不接 `user` 的页面（`App.jsx:164`），因为它没有写操作。

**菜单过滤只有一条规则。** `MENU` 有 9 项（`App.jsx:33-43`），只有 `/users` 带 `adminOnly: true`：

```jsx
// frontend/src/App.jsx:68-76
const menuItems = useMemo(
  () => MENU.filter((m) => !m.adminOnly || user.role === 'admin').map(...),
  [user.role],
)
```

真实映射是：**管理员看到 9 项，其余所有人（客服、内容运营、产研、运维）看到 8 项**，差别只有"用户管理"。代码里没有"三个角色三套菜单"这回事。

真正的角色差异在页面内部，靠 `user.role` 算一个 `canWrite`：

| 页面 | 判断式 | 位置 | 效果 |
|---|---|---|---|
| Knowledge | `['admin','content_ops'].includes(user?.role)` | `Knowledge.jsx:30` | 隐藏"新增文档" |
| Ontology | 同上 | `Ontology.jsx:26` | 隐藏增删改，操作列显示"只读" |
| Skills | 同上 | `Skills.jsx:32` | 隐藏"新建技能"，Drawer 正文变 `readOnly` |
| Duty | 同上 | `Duty.jsx:26` | 隐藏"排班" |
| Users | `user?.role === 'admin'` | `Users.jsx:22` | 隐藏新建，状态列从 Switch 降级成 Tag |

**路由层没有守卫。** `App.jsx:158-171` 只是把组件挂上去，没有"角色不匹配就 Navigate"。客服手输 `#/users` 能打开用户管理页，只是按钮藏了。这一层靠后端兜：写操作要 `admin_only`（`backend/app/api/routers/users.py:47`），但 `GET /api/users` 只要登录（`users.py:30`），所以客服真能看到全员名单。内部系统，名单不算敏感，但它确实不是"前端权限"。

**登录态三步走**（`App.jsx:46-66`）：

1. `useState(currentUser())` 先从 localStorage 拿一份缓存用户，首屏不白屏；
2. `booting` 初值 `Boolean(getToken())`（`App.jsx:47`），有 token 就先显示"正在加载会话…"的 Spin（`App.jsx:78-86`），同时打 `GET /auth/me` 验真（`App.jsx:56-58`），失败就 `clearSession()`；
3. `loggedIn = Boolean(getToken() && user && user.username)`（`App.jsx:66`），未登录只挂一条 `/login` 路由（`App.jsx:88-95`）。

关键点：localStorage 里的 `hm_user` 用户能改，所以真实角色以 `/auth/me` 返回的为准，本地那份只用于首屏渲染。

### 2.4 精读：TicketDetail.jsx（544 行）

全项目最复杂的一页。

**两个接口一起拉。** `load` 用 `Promise.all` 并发拉详情和时间线（`TicketDetail.jsx:70-73`）：

```js
const [d, t] = await Promise.all([
  api.get(`/tickets/${ticketNo}`),
  api.get(`/tickets/${ticketNo}/timeline`),
])
```

拆两个接口而不是一个大接口，因为时间线要查三张表（`TicketEvent` / `OperationLog` / `AgentRun`，`backend/app/api/routers/tickets.py:171-179`），首屏正文不需要等它。代价是每轮询一次打两个请求。

**AI 卡片的字段契约——最容易写错的地方。** 后端 `ticket_detail()` 是 `ticket_brief()` 的结果 `update()` 上去的（`backend/app/services/ticket_service.py:149-171`），所以详情响应里**同时存在两套 AI 字段**：

- 平铺那套来自 `ticket_brief()`：`ai_status`、`ai_confidence`、`ai_need_human`、`ai_adopted`、`ai_business_line_label`、`ai_problem_type_label`（`ticket_service.py:90-97`）；
- 嵌套那套来自 `ai_card()`，整个塞进 `ai` 键（`ticket_service.py:166`）：`ai.status / ai.confidence / ai.needs_human / ai.summary / ai.solution / ai.evidence / ai.talk_track / ai.verdict / ai.model / ai.adopted`（`ticket_service.py:116-138`）。

页面用的是**嵌套那套**（`TicketDetail.jsx:190` 起）。为什么容易写错：

1. **同一个值两套名字，且都真实存在。** 写 `data.ai_status` 在详情页不报错、不警告，只是拿到另一份拷贝——值大多一样所以测不出来，等某次只更新了嵌套对象，页面就悄悄显示旧状态。
2. **`needs_human` 少了 `ai_` 前缀。** 列名 `ai_need_human`（`ticket_service.py:124` 的 `"needs_human": ticket.ai_need_human` 就是这次改名），列表接口给 `ai_need_human`（`ticket_service.py:92`），详情页读 `ai.needs_human`（`TicketDetail.jsx:311`）。同一份数据在两层里三个名字。
3. **`ai_latency_ms` / `ai_tokens` 反而平铺。** 它们不在工单表上，是拿 `ai_trace_id` 反查最近一条 `AgentRun` 取的（`ticket_service.py:144-148,167-168`）。所以耗时和 token 在顶层，`ai.model` 在嵌套层。下面这行同时引用了两层：

```jsx
// frontend/src/pages/TicketDetail.jsx:404-408
{ai.model || 'heuristic'} · {data.ai_latency_ms || 0} ms · {data.ai_tokens || 0} tokens
```

`|| 0` 还有第二层坑：查不到 run 时后端返回 `0`（`ticket_service.py:167` 的 `run.latency_ms if run else 0`），和"真的只花了 0 ms"在 UI 上长得一样。

**`ai_status` 只有四个值。** 别被工单状态里的 `pending_confirm` 带偏——那是 `ticket.status`（`backend/app/api/routers/health.py:20`）。`ai_status` 全项目四处赋值：建单/重投 `queued`（`ticket_service.py:186,235,514`）、runtime 开跑 `processing`（`agent_service/app/runtime.py:298`）、写回成功 `done`（`agent_service/app/writeback.py:97`）、异常 `failed`（`runtime.py:632`）。

UI 对这四个值的表达是三分支（`TicketDetail.jsx:296-439`）：

| `ai.status` | UI |
|---|---|
| `done` | 完整卡片：分类 + 置信度条 + 摘要 + 方案 + 证据 + 话术 + 采纳按钮 |
| `failed` | 红色 Alert："AI 分析失败，可点击右上角重新分析"（`:430-431`） |
| 其它（`queued`/`processing`/任何未知值） | 转圈 + 文案，`queued` 说"事件已进入队列，等待 Agent 接力…"，其余说"Agent 正在处理，页面会自动刷新"（`:432-439`） |

`AI_STATUS_META` 里也没有 `pending_confirm`（`api.js:89-95`），只有 `none/queued/processing/done/failed`。这是对的——AI 状态确实没有"待确认"阶段。

**轮询：起于 queued，止于离开 queued/processing，没有次数上限。**

```js
// frontend/src/pages/TicketDetail.jsx:87-91
useEffect(() => {
  if (!data || !['queued', 'processing'].includes(data.ai?.status)) return undefined
  const timer = setInterval(load, 4000)
  return () => clearInterval(timer)
}, [data, load])
```

三个细节：

- **间隔 4 秒**。实测一次完整分析 96.8 秒、5 个阶段，4 秒够看到阶段跳变，又不至于打穿后端。
- **停的条件是"状态离开 queued/processing"**，不是"到了 done"，所以 `failed` 也会停，页面不会对着失败单子刷到天荒地老。
- **依赖数组里有 `data`**，而 `load` 每次 `setData` 新对象 → 每轮轮询后 effect 重跑，清旧定时器建新的。效果等价于"每 4 秒一次"，但语义是**重挂定时器**而非固定节拍。

没做的事：没有最大轮询次数、没有退避、页面隐藏时不暂停。后端要是卡在 `processing`（`AGENTS.md` 3.2 说的"三处漏改一处"就这样），这个页面每 4 秒打两个请求直到关标签页。

**`ai_solution` 是数组，渲染成分步条目。** 后端在 `ai_card()` 里做了形状归一（`ticket_service.py:107-115`）：存的是 `{"steps": [...]}` 就先取出 `steps`，每步只留 `step / action / owner`。前端因此可以直接 map：

```jsx
// frontend/src/pages/TicketDetail.jsx:348-364
{(ai.solution || []).map((s) => (
  <div className="step-item" key={`${s.step}-${s.action}`}>
    <div className="step-idx">{s.step}</div>
    <div>
      <div style={{ fontSize: 13.5, color: '#0f172a' }}>{s.action}</div>
      {s.owner && <Text type="secondary">责任方：{s.owner}</Text>}
    </div>
  </div>
))}
```

实测一次分析给 5 步。`key` 用 `step-action` 拼接而不是下标：React 按 key 复用 DOM，方案重排时下标 key 会让"第 3 步"的动画串到别的步骤上。

**`ai_evidence` 5 条，展示"来源类型 + 标题 + 片段 + 分数"。**

```jsx
// frontend/src/pages/TicketDetail.jsx:369-391
<Tag color={e.source_type === 'user_supplement' ? 'orange'
  : e.source_type === 'history_case' ? 'green' : 'blue'}>
  {e.source_type_label || e.source_type}
</Tag>
<div style={{ fontWeight: 600 }}>{e.title || '—'}</div>
<div style={{ color: '#64748b' }}>{(e.snippet || '').slice(0, 120)}</div>
```

三路语料用颜色区分：用户补充橙、历史经验绿、业务文档蓝（`TicketDetail.jsx:371-379`），跟 `Knowledge.jsx:106` 页头那行权重文案（0.2 / 0.5 / 0.3）是同一套概念。`snippet` 截 120 字（`:385`），不截一条证据能把右栏撑到屏幕外。

**`needs_human=true` 只多一条黄条，采纳按钮不禁用。**

```jsx
// frontend/src/pages/TicketDetail.jsx:314-322
{ai.needs_human && (
  <Alert type="warning" showIcon style={{ marginTop: 12 }}
    message="AI 建议转人工复核"
    description="置信度不足或涉及投诉/退费风险，采纳前请人工确认。" />
)}
```

按钮在 `TicketDetail.jsx:418-427`，没有 `disabled={ai.needs_human}`。这是刻意留的口子：后端 `adopt_ai()` 当 `card["needs_human"] and not note` 时自动补一句"客服确认采纳（AI 标记需人工介入）"（`backend/app/services/ticket_service.py:433-435`），保证反馈数据集能区分"人看过"和"人没看就点"。

置信度条三档（`TicketDetail.jsx:36-49`）：`value >= 0.6` 且不需人工 → 绿 `#16a34a`；`>= 0.6` 但需人工 → 橙 `#f59e0b`；`< 0.6` → 红 `#dc2626`。实测那次 0.4 显示红色 40%。注意 `< 0.6` 时不论 needs_human 都红——把"低置信"和"要人看"压进一个色值。

**采纳之后页面怎么变。** 前端调 `POST /tickets/{no}/adopt`（`TicketDetail.jsx:96`），成功后只做三件事：弹固定文案、关弹窗、`load()`（`:97-99`）。界面变化全部来自重新拉回的数据：

- 采纳按钮消失，换成绿色 Alert "已于 xxx 采纳 AI 方案"（`:410-416`，判据 `ai.adopted`）；
- 顶部出现处理人 Tag（`:209-214`）；
- 流转记录多一条 `action="adopt"` 的日志，Timeline 给它绿色（`:264`）。

```jsx
// frontend/src/pages/TicketDetail.jsx:209-214
{data.assignee_name && (
  <Tag color="cyan">
    处理人 {data.assignee_name}
    {data.assignee_role_label ? ` · ${data.assignee_role_label}` : ''}
  </Tag>
)}
```

**"派给了谁"这里有个真实的信息丢失。** 后端 adopt 的返回值里有 `routing.assigned`（布尔，当天有没有人值班）和 `routing.assignee_name`（`backend/app/services/ticket_service.py:416-423`），前端把整个返回值丢了，只弹固定文案"已按角色映射自动路由"。当 `assigned: false`（当天无排班）时页面照样说"已自动路由"，只是"处理人"Tag 不出现——用户得自己发现没人接。

**关单必须带解决说明。** `changeStatus('closed')` 不直接 PATCH，先开弹窗（`TicketDetail.jsx:135-137`），提交时带 `resolution_note`（`:155`）。注释写得很直白：闭环链路靠它判断"是否真正解决"，再决定沉淀经验还是转话术。不写也能关单（后端按"无法判定"处理），但页面把这条路径做得很显眼。

**Timeline 三块只画了两块。** `/timeline` 返回 `events` / `logs` / `runs`（`backend/app/api/routers/tickets.py:180-217`），页面用后两块：

- `logs` → "流转记录"（`TicketDetail.jsx:261-281`），只取前 20 条（`:263`），颜色按 `action` 前缀：`ai*` 蓝、`adopt` 绿、其余灰（`:264`）；
- `runs` → "Agent 执行轨迹"（`:442-482`），每条 run 一张内嵌卡，标题是状态 Tag + `trace_id`，右上角总耗时（`:450-456`）。

`events` 一次没读。可惜——`events` 带 `attempts`（`tickets.py:187`），也就是这条事件被投递了几次。排查"事件发了但 Agent 没跑"时，`attempts=1` 和 `attempts=5` 结论完全不同：前者是消费端没起，后者是消费端一直报错重试。这个字段现在 UI 上看不到。

**更硬的问题：`run.steps` 永远空数组。** 轨迹卡里 `List` 的数据源是 `run.steps`：

```jsx
// frontend/src/pages/TicketDetail.jsx:458-460
<List size="small" dataSource={run.steps || []} renderItem={(step) => (
```

但 `/timeline` 返回的 run **没有 `steps`**（`backend/app/api/routers/tickets.py:204-216`，只有 `id/trace_id/chain/status/steps_count/latency_ms/tokens/created_at`），`steps` 只在 `/tickets/{no}/ai` 里（`tickets.py:244-256`）。所以这张卡能显示"有一次 run、成功、48 秒、trace_id 多少"，下面一个 step 都列不出来——`Empty` 也不出现，因为 `runs.length` 为真（`:443`），走的是"有 run 但 List 空"的分支。要修就两条路：`/timeline` 补 `steps`，或页面加一次 `GET /tickets/{no}/ai`。

### 2.5 精读：Dashboard.jsx（306 行）

**三个接口并发，两个刷新节奏。**

```js
// frontend/src/pages/Dashboard.jsx:60-64
const [o, a, r] = await Promise.all([
  api.get(`/dashboard/overview?days=${days}`),
  api.get('/dashboard/agents'),
  api.get('/dashboard/recent?limit=8'),
])
```

`overview` 拿聚合数字 + 趋势 + 按状态分布；`agents` 拿 6 个 Agent 的键指标（`classify/extract/recommend/talktrack/deposit/writeback`，`common/ai_contract.py:13`）；`recent` 拿最近 8 条 run 和 8 张工单。两个开关都在页头（`Dashboard.jsx:94-112`）：左边选 7/14/30 天，右边选"实时/暂停"，实时每 6 秒重拉一次（`:77-81`），暂停则 `if (!live) return undefined` 不起定时器。

**四张 KPI 卡，不是六张。** 第一行 4 张（`Dashboard.jsx:116-144`）：

| 卡片 | 值 | 脚注 | 数据来源 |
|---|---|---|---|
| 工单总量（渐变底） | `tickets.total` | 今日新增 `today_created` / 今日关单 `today_closed` | `overview.tickets` |
| AI 完成分析 | `tickets.ai.done` | 排队 / 分析中 / 失败 | `overview.tickets.ai` |
| 卡片采纳率 | `adopt_rate * 100` | 已采纳 / 需人工 | 同上 |
| 平均耗时 / P95 | `avg_latency_ms` | P95 / tokens | 同上 |

第二行左是 6 张 Agent 小卡（`Dashboard.jsx:162-192`，每张显示处理量 / 平均 ms / P95 / 最近时间），右是趋势图 + 按状态分布（`:196-216`）。第三行是"最新处理记录"表（run 级，`:222-273`）和"最近更新的工单"列表（`:276-301`）。

**P95 不是前端算的。** `_p95(latencies)` 在 `backend/app/api/routers/dashboard.py:138` 算好返回，Agent 那个 P95 也是（`:210`）。前端只显示。这点很重要：分位数别靠前端从"最近 8 条"里推，样本量不够。同理 `avg_latency_ms` 在后端就把 `ai_latency_ms <= 0` 排除了（`dashboard.py:69-76`），因为老数据里那些 0 会把均值拉成 0。

**趋势补零在后端。** `series` 是固定 `days` 长度的数组：

```python
# backend/app/api/routers/dashboard.py:107-116
for i in range(days):
    d = (start.date() + timedelta(days=i)).isoformat()
    series.append({"date": d, "created": int(created_rows.get(d, 0)),
                   "closed": int(closed_rows.get(d, 0))})
```

`created_rows` / `closed_rows` 是 `GROUP BY date` 的结果，某天没单就不在 dict 里，`.get(d, 0)` 补 0。所以前端拿到的永远连续，不用自己补——这也是它只用 32 行 SVG 就画完的原因。

**人效折算：后端算了，前端没画。** `overview.efficiency` 里有 `human_minutes_saved / human_hours_saved / auto_resolved`（`dashboard.py:150-154`），算法是"采纳过的 +12 分钟，只有分析没采纳的 +6 分钟"（`dashboard.py:86-89`）。但 `frontend/src` 里搜不到 `efficiency`——这块数据没出现在任何页面上。

**趋势图是手写 SVG，不是图表库。** `Trend`（`Dashboard.jsx:17-49`）：取 `created` 和 `closed` 的最大值归一（`:21`），把点映射成 `M/L` 拼 `path`（`:23-26`），画三条水平网格线（`:35-37`），给 `created` 加渐变填充（`:29-33,38`）。`package.json:11-18` 里确实没有 echarts / recharts / chart.js。

### 2.6 精读：Graph.jsx（323 行）

**没有图库，力导向自己写。** `layout()` 从 `Graph.jsx:19` 开始，四种力：

| 力 | 公式 | 位置 | 作用 |
|---|---|---|---|
| 斥力 | `f = 900 / d²`，沿连线对推 | `Graph.jsx:55-60` | 防止节点叠一起 |
| 弹簧 | `f = (d - 110) * 0.012` | `Graph.jsx:67-71` | 有关系的拉到约 110px |
| 向心 | `v += (中心 - p) * 0.0025` | `Graph.jsx:73-75` | 防止整图飘出画布 |
| 阻尼 | `v *= 0.72` | `Graph.jsx:78-79` | 让迭代收敛，不然一直振 |

初始位置按类型分扇形（`Graph.jsx:27-35`）：每种 `type` 占一个角度区间，半径 `150 + (ti % 3) * 45` 错开三档。**220 轮迭代跑完一次性返回坐标**（`:41`），不是动画，也不逐帧重算。

代价是复杂度：斥力那段双重循环（`:43-62`），160 节点 = 12720 对距离 × 220 轮 ≈ 280 万次。`useMemo` 缓存结果，只在 `graph` 变时重算（`:116`），所以只在切焦点时卡一下。节点上到 400 会明显卡——这也是接口把 `limit` 卡在 400 的原因（`backend/app/api/routers/ontology.py:96`）。

**数据从哪来。**

```js
// frontend/src/pages/Graph.jsx:98
const g = await api.get(`/ontology/graph?limit=160${focusCode ? `&focus=${encodeURIComponent(focusCode)}` : ''}`)
```

默认拉全量（上限 160），带 `focus` 时返回以该实体为中心的子图（后端说明在 `ontology.py:95`）。另一路 `/ontology/insights`（`Graph.jsx:111`）给右下角"本体洞察"卡：跨业务线反复出现的问题、高频问题类别、图后端类型（`:287-318`）。

**点击节点做什么。** `onClick={() => focusNode(n.code)}`（`:233`）→ 设 `focus` 并重新请求（`:119-122`）。hover 是另一套逻辑：只改本地状态不请求，用它高亮相邻边（`:194`）、边上显示关系名（`:206-216`）、右栏列最多 12 个邻居（`:124-134`）。

**`depth` 是纯展示变量。** `load(code, 2)` 把 `depth` 设成 2，页头 Tag 就写"聚焦 xxx · 2 跳"（`:167`）。但请求 URL 里**没有 depth 参数**（`:98` 只有 `limit` 和 `focus`），后端也只收 `focus` + `limit`（`ontology.py:95-96`）。跳数由后端 `store.payload()` 自己决定。那个"2 跳"是写死的文案，改不了行为。

**视觉细节**：`TYPE_COLORS` 六种类型六色（`Graph.jsx:7-14`），`problem_category` 半径 11、其余 8（`:224`），hover 时半径 +3 且描边加深（`:235-236`）；边用 `<marker>` 画箭头（`:186-189`），底色是 `styles.css:338-344` 的深色径向渐变。

### 2.7 其余 8 个页面

| 文件 | 路径 | 行数 | 一句话职责 | 最值得注意的 UI 细节 |
|---|---|---|---|---|
| Tickets.jsx | `/tickets` | 288 | 工单列表 + 新建 | AI 分类列有兜底：`r.business_line_label \|\| r.ai_business_line_label`（`Tickets.jsx:187-188`），人工改过分类时优先显示人改的 |
| Knowledge.jsx | `/knowledge` | 322 | 知识文档 CRUD + 检索试算 | 右侧"混合检索试算"把 `top_k=8` 的召回连分数一起显示（`Knowledge.jsx:84,196-224`），等于把 RAG 调参工具做进业务页 |
| Skills.jsx | `/skills` | 392 | 技能新建/编辑/发布/回滚 | 按环节分组渲染（`:146-149`），空组也占一张卡并写"该环节暂无技能"，不是整块消失 |
| Ontology.jsx | `/ontology` | 445 | 实体/关系/类型/审计四 Tab | `source === 'static'` 的实体删除按钮 `disabled`（`:256,263`），种子数据删不掉 |
| Routing.jsx | `/routing` | 322 | 派单规则 CRUD + 试算 | 结果两态：`needs_human` 为真只给黄 Alert，否则才显示命中角色/团队/当班人（`:244-258`） |
| Duty.jsx | `/duty` | 287 | 值班排班表 | 默认时间窗"昨天 ~ 未来 7 天"（`:30`），不是"本周"——要看昨天谁值班来对账 |
| Users.jsx | `/users` | 196 | 账号管理 | 非管理员看到 Tag 而不是 Switch（`:129-137`），同一格两种控件 |
| Login.jsx | `/login` | 100 | 登录 | 演示账号点击即填充（`:83-94`），表单初值就是 `admin/admin123`（`:70`） |

### 2.8 样式：有 token，但没穿透

`styles.css` 474 行，开头定义了 6 个变量（`:1-8`）：`--ink / --muted / --line / --brand / --brand-soft / --bg`。但往下组件级样式里混进大量字面量：侧边栏渐变 `#0b1224 → #111c3a`（`:33`）、品牌标 `#2f54eb → #7c3aed`（`:53`）、AI 卡描边 `#dbe3ff`（`:286`）、graph 底色 `#101a35 → #060b18`（`:341`）。准确说法是：**有 token，但只覆盖正文色和分割线，品牌色和深色底还是散装**。

JSX 内联也没用变量：`TicketDetail.jsx:38` 写死 `#f59e0b / #16a34a / #dc2626`，`Dashboard.jsx:200,204` 写死 `#2f54eb / #22c55e`，`Graph.jsx:7-14` 单独维护一张颜色表。换主题这几十处得一起改。

还有一段死代码：`.skill-body`（`:351-362`）定义了深色等宽代码块，但 `Skills.jsx:268-274` 用的是 `Input.TextArea` + 内联 `fontFamily: 'Consolas, monospace'`，这个 class 没有任何引用。

## 3. 一条真实调用链

拿 `_写作规范.md` 4.1 那张工单（`WO202611270431`，"升级到3.2后连不上家里WiFi"）走一遍前端。

**第 1 步：建单（Tickets 页）。** `Tickets.jsx:68` 发 `POST /api/tickets`，body 来自表单（`:237-284`，`source` 默认 `app`、`priority` 默认 `normal`）。后端 369ms 返回，带 `ticket_no` 和 `ai_status=queued`。前端弹一句 `工单 ${created.ticket_no} 已创建，AI 分析已进入队列`（`:69`），然后 `load()` 刷新列表——**不跳转、不等 AI**。这是整套设计的前提：建单同步，分析异步。

**第 2 步：列表里看状态。** `Tickets.jsx:184-186` 判 `r.ai_status !== 'done'` 就只显示 `AI_STATUS_META` 的中文（"排队中"/"分析中"），不显示分类。这张单此刻在列表里就是两个灰字。

**第 3 步：进详情页，轮询开始。** 点行 → `navigate('/tickets/WO202611270431')`（`:151`）→ 匹配 `App.jsx:162` → `useParams()` 拿到单号（`TicketDetail.jsx:53`）。首屏 `Promise.all` 两个接口（`:70-73`），此时 `ai.status='queued'`，命中守卫（`:88`），起 4 秒定时器，AI 卡显示转圈 + "事件已进入队列，等待 Agent 接力…"（`:436`）。

**第 4 步：15:35:56 classify 完成。** 后端把 `ai_status` 改成 `processing`（`runtime.py:298`），下一轮轮询文案切成"Agent 正在处理，页面会自动刷新"（`:436` 另一半）。右栏出现一条 run，但如 2.4 所说 `run.steps` 为空，只能看到 run 头。

**第 5 步：15:37:05 写回 done。** `writeback.py:97` 置 `ai_status='done'`，同时写 `ai_summary / ai_solution / ai_evidence / ai_talk_track / ai_confidence / ai_need_human`。下一轮轮询拿到完整数据，命中 `ai.status === 'done'` 分支（`:296`），一次渲染出：业务线 Tag（空，AI 主动承认本体无对应业务线）、问题类别 `update_failed`、置信度 40%（红色）、`needs_human` 黄条、285 字摘要、5 步方案、5 条证据、4 段话术。守卫此时为假，定时器被清掉（`:88-90`）。

**第 6 步：采纳。** 点"一键采纳"→ 弹窗（`:486-503`）→ `POST /tickets/{no}/adopt`（`:96`）→ 后端置 `ai_adopted=true`、回写 `business_line/problem_type`（`ticket_service.py:436-439`）、按角色映射 + 当天值班表找人（`:443`）、写一条 `action='adopt'` 日志（`:444-454`）和一条 AIFeedback（`:455-470`）。前端 `load()` 后：按钮变绿色 Alert，顶部多"处理人 张三 · 内容运营"Tag，流转记录多一条绿日志。

**第 7 步：关单。** 点"关单"→ 弹窗强制填解决说明（`:521-541`）→ `PATCH /tickets/{no}` 带 `status='closed'` + `resolution_note`（`:155`）→ 后端发 `ticket.closed` → closure 链路判断"真解决还是假解决"。

## 4. 设计决策与反事实

| 决策 | 代码位置 | 不这么做会怎样（具体故障形态） |
|---|---|---|
| HashRouter 而不是 BrowserRouter | `main.jsx:3,28` | 生产由后端托管 `dist`（`AGENTS.md` 第 2 节），刷新 `/tickets/WO...` 时后端没这条路由，直接 404 白屏。Hash 的 `#` 部分不发请求，刷新永远命中 `index.html` |
| token 放 localStorage | `api.js:1-11` | 放内存刷新即掉登录，每次进详情页都要重登。代价是 XSS 可读，靠后端 401 兜底 |
| 401 跳转写 `window.location.hash` | `api.js:53` | `api.js` 在组件树外，拿不到 router 实例，只能改 hash 让 router 自己响应 |
| `/auth/login` 进 401 白名单 | `api.js:51` | 不排除的话，密码输错 → 401 → 清 session + 跳 login → `Login.jsx:16` 的 `setError` 被覆盖，用户只看到页面闪一下 |
| 详情页拆两个接口 | `TicketDetail.jsx:70-73` | 合成一个，时间线查三张表（`tickets.py:171-179`）会拖慢首屏，而 90% 停留时间在看左边正文 |
| 轮询只在 queued/processing | `TicketDetail.jsx:88` | 无条件 `setInterval`，三个月前的老单子打开也每 4 秒打两请求，10 个人开着就是每分钟 300 个请求 |
| 轮询间隔 4 秒 | `TicketDetail.jsx:89` | 1 秒让 QPS 翻四倍且没新信息（单阶段最短 11 秒）；10 秒用户会觉得"卡住了" |
| 方案步骤 key 用 `step-action` 拼 | `TicketDetail.jsx:350` | 用下标 key，重分析后方案变了 React 按位置复用 DOM，第 1 步的状态会串到新内容 |
| `needs_human` 不禁用采纳 | `TicketDetail.jsx:418-427` | 禁用了等于把决策权交给模型——40% 置信度的方案也会对。后端用"自动补 note"记录人确认过（`ticket_service.py:433-435`） |
| P95 在后端算 | `dashboard.py:138,210` | 前端从"最近 8 条 run"算 P95 样本量不足，分位数会乱跳 |
| 趋势补零在后端 | `dashboard.py:107-116` | 前端补零要在客户端造日期序列、还要处理时区，放后端一次算完，前端只画线 |
| 力导向一次算完不搞动画 | `Graph.jsx:41-81,116` | 每帧重算 160 节点 × 220 轮会占满主线程，页面直接卡死；一次算完 + `useMemo` 只在切焦点时卡 100ms |

## 5. 坑与陷阱

**坑 1：`ai` 双层契约，写错不报错只空着。**

现象：详情页某字段空白，控制台无报错、网络 200。

根因：`ticket_detail()` 把 `ticket_brief()` 的扁平 `ai_*` 和 `ai_card()` 的嵌套 `ai` 一起返回（`backend/app/services/ticket_service.py:149-171`）。写 `data.ai_summary` 拿到 `undefined`——brief 里没有这个键（`ticket_service.py:78-102`），必须写 `data.ai.summary`；反过来写 `data.ai.ai_status` 也是 `undefined`。

修法：详情页统一 `const ai = data.ai || {}`（`TicketDetail.jsx:190`）再往下取；列表页统一用扁平字段（`Tickets.jsx:187-188`）。

防复发：判断依据只有一条——**这个字段在 `ai_card()` 的返回 dict 里吗**（`ticket_service.py:116-138`）。在，写 `ai.xxx`；不在（如 `ai_latency_ms`），写 `data.xxx`。

**坑 2：`needs_human` 三个名字。**

现象：想按"是否需人工"筛选，试三个拼法只有一个通。

根因：列名 `ai_need_human`（`ticket_service.py:92,124` 引用）→ 列表 JSON `ai_need_human`（`:92`）→ 详情嵌套 `needs_human`（`:124`）→ 列表 query 参数 `ai_needs_human`（`backend/app/api/routers/tickets.py:42`，注意复数 needs）。四个位置三个拼法。

修法：前端筛选用的就是 query 名（`Tickets.jsx:30,49`），后端 `filters.get("ai_needs_human") in (True, "true", "1", 1)` 兼容字符串（`ticket_service.py:556`）。

防复发：`AGENTS.md` 3.4 已经把这条写成铁律——"是 `ai_need_human`，不是 `ai_needs_human`（后者是 AI 产出里的 JSON 键名）"。

**坑 3：`run.steps` 恒为空。**

现象："Agent 执行轨迹"每张 run 卡下一个 step 都没有，但 run 头正常、`steps_count` 有值。

根因：`/timeline` 的 run 投影不含 `steps`（`backend/app/api/routers/tickets.py:204-216`），`steps` 只在 `/tickets/{no}/ai`（`tickets.py:244-256`）。前端 `dataSource={run.steps || []}`（`TicketDetail.jsx:460`）拿到 `undefined`，List 渲染 0 行，且因为 `runs.length > 0` 连 `Empty` 都不显示（`:443`）。

修法：`/timeline` 的 run 投影补 `steps`，或详情页在 `ai.status==='done'` 时额外打一次 `/tickets/{no}/ai`。

防复发：这类"字段存在性"问题只能在契约层挡——`docs/api-contract.md:38` 列详情字段时没写 `runs[].steps`，写页面的人就按直觉写了。

**坑 4：`events.attempts` 取了不用。**

现象：想排查"事件投递失败"，页面上找不到任何重试次数。

根因：`timeline.events` 在 `load()` 里赋了值（`TicketDetail.jsx:75`），但全文只读 `logs`（`:263`）和 `runs`（`:443`）。`events` 里的 `status`（pending/sent）和 `attempts`（`tickets.py:186-187`）是排障最值钱的两个字段，一个都没画。`attempts=1` 说明消费端没起，`attempts=5` 说明消费端一直报错重试——结论完全不同，现在都看不到。

修法：在"流转记录"上面加一张小卡，按 `event_type` 列 `status` 和 `attempts`，`attempts > 1` 标红。

防复发：`load()` 里赋的每个 state 都要有消费点。

**坑 5：`pending_confirm` 不是 AI 状态。**

现象：有人以为 `ai_status` 有五个值，去 `AI_STATUS_META`（`api.js:89-95`）里找不到 `pending_confirm`，怀疑漏了。

根因：`pending_confirm` 是**工单状态**（`backend/app/api/routers/health.py:20`，`STATUS_META` 里有，`api.js:84`）。`ai_status` 只有四个值，赋值点见 2.4 那段枚举。

修法：不用修。`TicketDetail.jsx:432-439` 的兜底分支把所有非 done/failed 的值都当"处理中"，`pending_confirm` 万一出现也不崩。

防复发：分清楚两套状态机——`ticket.status` 有 5 值（`pending/processing/pending_confirm/resolved/closed`），`ai_status` 有 4 值。

**坑 6：采纳成功的文案与真实结果脱钩。**

现象：点了"一键采纳"，提示"已按角色映射自动路由"，但页面上没有"处理人"，也没人收到。

根因：`auto_assign()` 返回 `{"assigned": bool(user), ...}`（`backend/app/services/ticket_service.py:416-423`），当班无人时 `assigned=false`、`assignee_name=""`。前端 `adopt()` 把返回值整个丢了（`TicketDetail.jsx:96-97`），文案写死。

修法：`const res = await api.post(...)`，然后 `res.routing?.assigned ? '已派给 X' : '当班无人，请手动指派'`。

防复发：任何改变服务端状态的调用，都把返回体里能反映成败的字段用上。本项目三个类似调用里，`reanalyze` 是用了返回值的（`TicketDetail.jsx:125`），只有 adopt 丢。

**坑 7：轮询没有上限，卡住就一直打。**

现象：工单永远 `processing`，详情页一直转圈，网络面板每 4 秒两个请求。

根因：守卫只看状态（`TicketDetail.jsx:88`），没有计数。而 `processing` 卡死是已知故障模式——`AGENTS.md` 3.2 说得很清楚，`STAGE_TOPICS` / `chain_plan()` / `next_stage()` 漏改一处，链路静默断掉，`ai_status` 就停在 `processing`。

修法：加 `const polls = useRef(0)`，超过 30 次（2 分钟）就停并提示"分析超时，请点重新分析"。

防复发：凡是 `setInterval` 拉的自动刷新都要有"最多几次"这条线。本项目两个轮询点（`TicketDetail.jsx:89`、`Dashboard.jsx:79`）都没上限，Dashboard 那个至少还有"暂停"开关。

## 6. 与其他册的关系

**上游依赖**（这些册改了，本册要跟着改）：

- `01-数据契约层-common`：`common/models.py` 的 `TICKET_STATUSES` 决定 `/api/meta` 返回几个状态（`health.py:58`），`Tickets.jsx:80` 的下拉直接用它，加状态前端零改动；但 `api.js:81-87` 的 `STATUS_META` 不会自动多一项，得手改。
- `02-后端业务API-backend`：`ticket_brief()` / `ai_card()` 就是前端字段契约的全部来源，改这两个函数的键名 = 同时改前端列表页和详情页。
- `03-Agent编排-runtime`：`ai_status` 的四个值由 runtime + writeback 决定（`runtime.py:298,632`、`writeback.py:97`）。新增状态必须同步 `api.js:89-95` 和 `TicketDetail.jsx:296-439` 的三分支。
- `05-检索与图谱-rag`：`/ontology/graph` 返回的 `nodes[].type / name / code` 和 `edges[].relation_label` 是 `Graph.jsx` 的全部输入；`/ontology/insights` 决定右下角那张卡显示什么。

**下游被谁依赖**：没有。前端是叶子节点，只有"后端托管 dist"这一条，改完必须 `npm run build`，否则线上还是旧页面。

**改这里会波及哪里**：

- 改 `request()` → 11 个页面全受影响，加拦截器、改错误文案都在这一处。
- 改 `STATUS_META` / `AI_STATUS_META` → 三个消费点：`Tickets.jsx:178,185`、`TicketDetail.jsx:191,294`。
- 改 `MENU` → 侧边栏 + 页头标题（`App.jsx:127` 按 `selected` 反查 label）+ `selected` 计算（`App.jsx:97` 靠 `startsWith`，所以 `/tickets/WO...` 会正确高亮"工单中心"）。

## 7. 自测 10 问

1. `api.js` 里 401 跳转为什么排除 `/auth/login`？不排除会出现什么现象？
2. 详情响应里 `ai_status` 和 `ai.status` 同时存在，分别由哪个函数产生？
3. `ai_latency_ms` 为什么不在 `ai` 对象里？从哪张表取的？
4. `ai_status` 一共几个值？`pending_confirm` 属于哪套状态机？
5. 详情页轮询的间隔是多少、启动条件是什么、停止条件是什么？有没有次数上限？
6. `ai.solution` 里每一步有哪三个键？为什么 `key` 用 `step-action` 而不是下标？
7. `needs_human=true` 时页面做了哪件事、没做哪件事？后端靠什么保证人确实看过？
8. "Agent 执行轨迹"为什么列不出 step？要改成能列，动哪两个文件？
9. `Graph.jsx` 的力导向用了哪四种力？为什么 220 轮要一次算完而不是逐帧动画？
10. 前端有没有自己维护字段映射表？举两处，并说明后端哪个接口本来已经给了翻译好的中文。
