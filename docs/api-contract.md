# API 契约（前后端/各模块共同遵守）

- Base: `http://127.0.0.1:8000`，所有业务接口前缀 `/api`。
- 鉴权：`Authorization: Bearer <jwt>`；登录后 token 存 localStorage key `hm_token`。
- 列表统一返回：`{items:[], total, page, page_size, pages}`。
- 错误统一：HTTP 4xx/5xx + `{detail: "中文提示"}`。
- 时间：ISO8601 字符串（后端 `datetime.isoformat()`）。
- 角色（**唯一权威来源 `common/ontology.py:ROLE_LABELS`**）：`admin`(管理员) / `content_ops`(内容运营) / `customer_service`(客服) / `dev`(产研) / `ops`(运维)。
  前端不要写死角色中文，用 `GET /api/meta` 的 `roles`。

## 1. 认证 `/api/auth`
| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/auth/login` | body `{username,password}` → `{access_token, token_type:"bearer", user}` |
| GET | `/api/auth/me` | 当前用户 |
| POST | `/api/auth/password` | `{old_password,new_password}` |

User 结构：`{id, username, display_name, role, role_label, team, email, is_active, created_at}`

## 2. 用户 `/api/users`（admin 写）
- `GET /api/users?keyword&role&page&page_size`
- `POST /api/users` `{username,password,display_name,role,team,email}`
- `PATCH /api/users/{id}` `{display_name?,role?,team?,email?,is_active?}`
- `POST /api/users/{id}/reset-password` `{new_password}`

## 3. 工单 `/api/tickets`
- `GET /api/tickets?status&business_line&problem_type&priority&assignee_id&keyword&ai_needs_human&page&page_size&sort=-created_at`
- `POST /api/tickets` `{title,content,source,priority,device_model,app_version,user_contact,extra_info?,business_line?}` → 工单详情（立即返回，不等 AI）
- `GET /api/tickets/{ticket_no}` → 详情（含 `ai` 卡片 + `assignee`）
- `PATCH /api/tickets/{ticket_no}` `{status?,priority?,assignee_id?,business_line?,problem_type?,resolution?,extra_info?}`
- `POST /api/tickets/{ticket_no}/comments` `{content}` → 追加沟通记录（写 OperationLog action=comment）
- `POST /api/tickets/{ticket_no}/adopt` `{note?}` → 一键采纳：落库 AI 分类/方案、按角色映射自动派单、写操作日志
- `POST /api/tickets/{ticket_no}/reject` `{reason}` → 驳回 AI 建议（负样本）
- `POST /api/tickets/{ticket_no}/reanalyze` → 重新投递事件（幂等键换 trace）
- `GET /api/tickets/{ticket_no}/timeline` → `{events:[], logs:[], runs:[]}`
- `GET /api/tickets/{ticket_no}/ai` → `{card, runs, feedback}`

Ticket 详情关键字段：`ticket_no,title,content,status,status_label,priority,source,business_line,problem_type,function_module,device_model,app_version,assignee_id,assignee_name,resolution,extra_info,created_at,updated_at,ai_status,ai_business_line,ai_problem_type,ai_confidence,ai_needs_human,ai_summary,ai_solution,ai_steps[],ai_talk_track,ai_adopted,ai_adopted_by,ai_adopted_at,ai_model,ai_latency_ms,trace_id`

## 4. 值班 `/api/duty`
- `GET /api/duty/roster?start&end&role` → 排班列表
- `POST /api/duty/roster` `{duty_date,role,user_id,shift,note}`（ops_admin）
- `PATCH /api/duty/roster/{id}` / `DELETE /api/duty/roster/{id}`
- `GET /api/duty/today` → `[{role, role_label, user_id, display_name, shift}]`
- `GET /api/duty/oncall?role&business_line` → 当前当班人（先精确 role，再按 business_line 兜底）

## 5. 派单规则 `/api/routing`
- `GET /api/routing/rules` / `POST` / `PATCH /{id}` / `DELETE /{id}`
- `POST /api/routing/simulate` `{business_line?,problem_type?,needs_human?}` → `{target_role,target_role_label,candidates:[{user_id,display_name,shift,source}],needs_human,reason}`

## 6. AI 卡片与度量 `/api/ai`
- `GET /api/ai/runs?ticket_no&status&agent&page`
- `GET /api/ai/feedback?page&signal`
- `GET /api/ai/metrics?days=7` → `{total_runs,success_rate,avg_latency_ms,by_agent:[{agent,runs,success_rate,avg_latency_ms}],adopt_rate,reject_rate,confidence_buckets,needs_human_rate}`

## 7. 知识图谱与本体 `/api/ontology`
- `GET /api/ontology/graph?center_type=problem_category&center_code=xxx&depth=2&limit=80` → `{nodes:[{id,type,code,name,props,degree}],edges:[{source,target,type,name}]}`
- `GET /api/ontology/entities?type&keyword&page` / `POST` / `PATCH /{id}` / `DELETE /{id}`
- `GET /api/ontology/relations?...` / `POST` / `PATCH /{id}` / `DELETE /{id}`
- `GET /api/ontology/types`
- `GET /api/ontology/audits?page&action&target_type`
- `GET /api/ontology/insights` → `{cross_line:[{problem_code,problem_name,lines:[],ticket_count}],hot:[...],orphan:[...]}`

## 8. 技能 `/api/skills`
- `GET /api/skills?stage&status&keyword&page`
- `POST /api/skills` `{name,slug,stage,description,content,enabled}`
- `GET /api/skills/{id}` → 含 `versions[]`、`active_version`
- `POST /api/skills/{id}/publish` `{content,change_note}` → 新版本置为 active（下一单生效）
- `POST /api/skills/{id}/rollback` `{version}`
- `PATCH /api/skills/{id}` `{enabled?,stage?,description?}`
- `DELETE /api/skills/{id}`

## 9. 大屏 `/api/dashboard`
- `GET /api/dashboard/overview?days=7` → 工单/自动化/采纳率/节省人力/趋势序列/状态分布/业务线分布
- `GET /api/dashboard/agents` → 5 Agent + 回流消费者状态、成功率、P95 耗时、队列深度、最新处理记录
- `GET /api/dashboard/recent?limit=8`

## 10. 知识库 `/api/knowledge`
- `GET /api/knowledge/docs?keyword&doc_type&page`
- `POST /api/knowledge/docs` `{title,doc_type,business_line,content}`
- `POST /api/knowledge/docs/{id}/reindex`
- `GET /api/knowledge/docs/{id}/chunks`
- `GET /api/knowledge/search?q=xxx&top_k=5` → 三路加权检索（文档/用户补充/历史经验）命中证据

## 11. Agent 服务（独立部署时）
- `GET /healthz`、`GET /api/agent/status`、`POST /api/agent/trigger` `{ticket_no}`

## 12. 事件契约（Kafka）
Topic `hm.ticket.events`，消息体 = `common.events.TicketEvent`：
```json
{"event_id":"uuid","event_type":"ticket.created|ticket.updated|ticket.closed",
 "occurred_at":"iso","trace_id":"hex","idempotency_key":"WO...:ticket.updated:v3",
 "before":{...}|null,"after":{...},"changed_fields":["status"],
 "binlog":{"database":"hm_pad","table":"ticket","type":"INSERT|UPDATE","pos":3,"ts_ms":1700000000000}}
```
下游 Topic：`hm.agent.classify|extract|recommend|talktrack|deposit|result|writeback`，消息体 = `common.events.StageMessage`。
