import React, { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Divider,
  Empty,
  Form,
  Input,
  List,
  Modal,
  Row,
  Space,
  Spin,
  Tag,
  Timeline,
  Tooltip,
  Typography,
  message,
} from 'antd'
import {
  ArrowLeftOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  ExperimentOutlined,
  RobotOutlined,
  SendOutlined,
} from '@ant-design/icons'
import { useNavigate, useParams } from 'react-router-dom'
import { api, AI_STATUS_META, fmtTime, STATUS_META } from '../api'

const { Text, Paragraph } = Typography

function ConfidenceBar({ value, needsHuman }) {
  const pct = Math.round((value || 0) * 100)
  const color = value >= 0.6 ? (needsHuman ? '#f59e0b' : '#16a34a') : '#dc2626'
  return (
    <div style={{ minWidth: 180 }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, color: '#64748b' }}>
        <span>置信度</span>
        <span style={{ color, fontWeight: 650 }}>{pct}%</span>
      </div>
      <div style={{ height: 6, background: '#eef1f8', borderRadius: 999, marginTop: 6 }}>
        <div style={{ width: `${pct}%`, height: '100%', background: color, borderRadius: 999 }} />
      </div>
    </div>
  )
}

export default function TicketDetail() {
  const { ticketNo } = useParams()
  const navigate = useNavigate()
  const [data, setData] = useState(null)
  const [timeline, setTimeline] = useState({ events: [], logs: [], runs: [] })
  const [loading, setLoading] = useState(true)
  const [acting, setActing] = useState(false)
  const [adoptOpen, setAdoptOpen] = useState(false)
  const [rejectOpen, setRejectOpen] = useState(false)
  const [closeOpen, setCloseOpen] = useState(false)
  const [comment, setComment] = useState('')
  const [adoptForm] = Form.useForm()
  const [rejectForm] = Form.useForm()
  const [closeForm] = Form.useForm()

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [d, t] = await Promise.all([
        api.get(`/tickets/${ticketNo}`),
        api.get(`/tickets/${ticketNo}/timeline`),
      ])
      setData(d)
      setTimeline(t)
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [ticketNo])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    if (!data || !['queued', 'processing'].includes(data.ai?.status)) return undefined
    const timer = setInterval(load, 4000)
    return () => clearInterval(timer)
  }, [data, load])

  const adopt = async ({ note }) => {
    setActing(true)
    try {
      await api.post(`/tickets/${ticketNo}/adopt`, { note: note || '' })
      message.success('已采纳 AI 方案，工单已按角色映射自动路由')
      setAdoptOpen(false)
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setActing(false)
    }
  }

  const reject = async ({ reason }) => {
    setActing(true)
    try {
      await api.post(`/tickets/${ticketNo}/reject`, { reason: reason || '' })
      message.success('已驳回，反馈已进入飞轮数据集')
      setRejectOpen(false)
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setActing(false)
    }
  }

  const reanalyze = async () => {
    setActing(true)
    try {
      const res = await api.post(`/tickets/${ticketNo}/reanalyze`, {})
      message.success(`已重新投递分析事件（${res.idempotency_key || 'ok'}）`)
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setActing(false)
    }
  }

  const changeStatus = async (status) => {
    if (status === 'closed') {
      setCloseOpen(true)
      return
    }
    setActing(true)
    try {
      await api.patch(`/tickets/${ticketNo}`, { status })
      message.success('状态已更新')
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setActing(false)
    }
  }

  const closeTicket = async ({ resolution }) => {
    setActing(true)
    try {
      // 关单必须带解决说明：闭环链路靠它判断「是否真正解决」，再决定沉淀经验还是转话术
      await api.patch(`/tickets/${ticketNo}`, { status: 'closed', resolution_note: resolution || '' })
      message.success('已关单，闭环链路开始判断是否真正解决')
      setCloseOpen(false)
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setActing(false)
    }
  }

  const submitComment = async () => {
    if (!comment.trim()) return
    setActing(true)
    try {
      await api.post(`/tickets/${ticketNo}/comments`, { content: comment.trim() })
      setComment('')
      message.success('已添加沟通记录')
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setActing(false)
    }
  }

  if (loading && !data) {
    return (
      <div style={{ padding: 80, textAlign: 'center' }}>
        <Spin size="large" />
      </div>
    )
  }
  if (!data) return <Empty description="工单不存在" />

  const ai = data.ai || {}
  const aiMeta = AI_STATUS_META[ai.status] || {}
  const statusMeta = STATUS_META[data.status] || {}

  return (
    <div>
      <div className="page-head">
        <div>
          <Button type="link" icon={<ArrowLeftOutlined />} style={{ paddingLeft: 0 }} onClick={() => navigate('/tickets')}>
            返回列表
          </Button>
          <h2 className="page-title" style={{ marginTop: 2 }}>
            {data.title}
          </h2>
          <Space size={8} style={{ marginTop: 6 }} wrap>
            <Tag>{data.ticket_no}</Tag>
            <Tag color={statusMeta.color}>{statusMeta.text || data.status}</Tag>
            <Tag color="default">{data.priority}</Tag>
            {data.team && <Tag color="geekblue">团队 {data.team}</Tag>}
            {data.assignee_name && (
              <Tag color="cyan">
                处理人 {data.assignee_name}
                {data.assignee_role_label ? ` · ${data.assignee_role_label}` : ''}
              </Tag>
            )}
          </Space>
        </div>
        <Space wrap>
          <Button icon={<ExperimentOutlined />} loading={acting} onClick={reanalyze}>
            重新分析
          </Button>
          <Button onClick={() => changeStatus('processing')} loading={acting}>
            标记处理中
          </Button>
          <Button type="primary" ghost onClick={() => changeStatus('resolved')} loading={acting}>
            标记已解决
          </Button>
          <Button onClick={() => changeStatus('closed')} loading={acting}>
            关单
          </Button>
        </Space>
      </div>

      <Row gutter={[14, 14]}>
        <Col xs={24} xl={14}>
          <Card className="soft-card" bordered={false} title="问题描述">
            <Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 12 }}>{data.content}</Paragraph>
            <Descriptions size="small" column={2} styles={{ label: { color: '#64748b', width: 92 } }}>
              <Descriptions.Item label="来源">{data.source}</Descriptions.Item>
              <Descriptions.Item label="报障人">{data.reporter_name || '—'}</Descriptions.Item>
              <Descriptions.Item label="设备型号">{data.device_model || '—'}</Descriptions.Item>
              <Descriptions.Item label="App 版本">{data.app_version || '—'}</Descriptions.Item>
              <Descriptions.Item label="业务线">{data.business_line_label || '—'}</Descriptions.Item>
              <Descriptions.Item label="问题类别">{data.problem_type_label || '—'}</Descriptions.Item>
              <Descriptions.Item label="功能模块">{data.function_module || '—'}</Descriptions.Item>
              <Descriptions.Item label="解决说明">{data.resolution || '—'}</Descriptions.Item>
            </Descriptions>
            <Divider style={{ margin: '16px 0 12px' }} />
            <Space.Compact style={{ width: '100%' }}>
              <Input
                placeholder="补充沟通记录、排查结论…"
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                onPressEnter={submitComment}
              />
              <Button type="primary" icon={<SendOutlined />} onClick={submitComment} loading={acting}>
                添加
              </Button>
            </Space.Compact>
          </Card>

          <Card className="soft-card" bordered={false} title="流转记录" style={{ marginTop: 14 }}>
            <Timeline
              items={(timeline.logs || []).slice(0, 20).map((log) => ({
                color: log.action?.startsWith('ai') ? 'blue' : log.action === 'adopt' ? 'green' : 'gray',
                children: (
                  <div>
                    <Space size={8} wrap>
                      <Tag bordered={false} color="default">
                        {log.action}
                      </Tag>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {log.actor_name || 'system'} · {fmtTime(log.created_at)}
                      </Text>
                    </Space>
                    <div style={{ fontSize: 13, color: '#334155', marginTop: 3 }}>{log.detail}</div>
                  </div>
                ),
              }))}
            />
            {!timeline.logs?.length && <Empty description="暂无记录" image={Empty.PRESENTED_IMAGE_SIMPLE} />}
          </Card>
        </Col>

        <Col xs={24} xl={10}>
          <Card
            className="ai-card"
            bordered={false}
            title={
              <Space>
                <RobotOutlined style={{ color: '#2f54eb' }} />
                <span>AI 智能分析</span>
              </Space>
            }
            extra={<Tag color={aiMeta.color}>{aiMeta.text || ai.status}</Tag>}
          >
            {ai.status === 'done' ? (
              <>
                <div className="ai-head">
                  <div>
                    <div style={{ fontSize: 12, color: '#64748b' }}>业务线 / 问题类别</div>
                    <Space size={6} style={{ marginTop: 4 }}>
                      <Tag color="geekblue" bordered={false}>
                        {ai.business_line_label || '—'}
                      </Tag>
                      <Tag color="blue" bordered={false}>
                        {ai.problem_type_label || '—'}
                      </Tag>
                      {ai.chain === 'closure' && <Tag color="purple">关单链路</Tag>}
                    </Space>
                  </div>
                  <ConfidenceBar value={ai.confidence} needsHuman={ai.needs_human} />
                </div>

                {ai.needs_human && (
                  <Alert
                    type="warning"
                    showIcon
                    style={{ marginTop: 12 }}
                    message="AI 建议转人工复核"
                    description="置信度不足或涉及投诉/退费风险，采纳前请人工确认。"
                  />
                )}

                <div className="ai-block-title">结论摘要</div>
                <Paragraph style={{ marginBottom: 0 }}>{ai.summary || '—'}</Paragraph>

                {!!ai.verdict_label && (
                  <>
                    <div className="ai-block-title">闭环判定</div>
                    <Space size={8} wrap>
                      <Tag
                        color={
                          ai.verdict === 'resolved' ? 'green' : ai.verdict === 'unresolved' ? 'volcano' : 'default'
                        }
                      >
                        {ai.verdict_label}
                      </Tag>
                      {ai.verdict_next && (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {ai.verdict_next === 'deposit' ? '→ 沉淀为历史工单经验' : '→ 生成话术并转人工'}
                        </Text>
                      )}
                    </Space>
                  </>
                )}

                <div className="ai-block-title">推荐方案</div>
                {(ai.solution || []).length ? (
                  (ai.solution || []).map((s) => (
                    <div className="step-item" key={`${s.step}-${s.action}`}>
                      <div className="step-idx">{s.step}</div>
                      <div>
                        <div style={{ fontSize: 13.5, color: '#0f172a' }}>{s.action}</div>
                        {s.owner && (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            责任方：{s.owner}
                          </Text>
                        )}
                      </div>
                    </div>
                  ))
                ) : (
                  <Text type="secondary">无</Text>
                )}

                {!!(ai.evidence || []).length && (
                  <>
                    <div className="ai-block-title">证据（三路混合检索）</div>
                    {(ai.evidence || []).map((e, idx) => (
                      <div className="evidence-row" key={`${e.source_id}-${idx}`}>
                        <Tag
                          color={
                            e.source_type === 'user_supplement'
                              ? 'orange'
                              : e.source_type === 'history_case'
                                ? 'green'
                                : 'blue'
                          }
                          bordered={false}
                        >
                          {e.source_type_label || e.source_type}
                        </Tag>
                        <div style={{ minWidth: 0 }}>
                          <div style={{ fontWeight: 600 }}>{e.title || '—'}</div>
                          <div style={{ color: '#64748b' }}>{(e.snippet || '').slice(0, 120)}</div>
                        </div>
                        <span style={{ marginLeft: 'auto', color: '#94a3b8' }}>
                          {typeof e.score === 'number' ? e.score.toFixed(3) : ''}
                        </span>
                      </div>
                    ))}
                  </>
                )}

                {ai.talk_track && (
                  <>
                    <div className="ai-block-title">客服话术</div>
                    <Paragraph copyable style={{ background: '#f8faff', padding: 12, borderRadius: 10 }}>
                      {ai.talk_track}
                    </Paragraph>
                  </>
                )}

                <Space style={{ marginTop: 8 }}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {ai.model || 'heuristic'} · {data.ai_latency_ms || 0} ms · {data.ai_tokens || 0} tokens
                  </Text>
                </Space>

                {ai.adopted ? (
                  <Alert
                    type="success"
                    showIcon
                    style={{ marginTop: 12 }}
                    message={`已于 ${fmtTime(ai.adopted_at)} 采纳 AI 方案`}
                  />
                ) : (
                  <Space style={{ marginTop: 14 }}>
                    <Tooltip title="按 AI 分类命中角色映射，自动路由到当班同学">
                      <Button type="primary" icon={<CheckCircleOutlined />} onClick={() => setAdoptOpen(true)}>
                        一键采纳
                      </Button>
                    </Tooltip>
                    <Button danger icon={<CloseCircleOutlined />} onClick={() => setRejectOpen(true)}>
                      驳回
                    </Button>
                  </Space>
                )}
              </>
            ) : ai.status === 'failed' ? (
              <Alert type="error" showIcon message="AI 分析失败" description="可点击右上角「重新分析」重试。" />
            ) : (
              <div style={{ padding: '28px 0', textAlign: 'center' }}>
                <Spin />
                <div style={{ marginTop: 12, color: '#64748b', fontSize: 13 }}>
                  {ai.status === 'queued' ? '事件已进入队列，等待 Agent 接力…' : 'Agent 正在处理，页面会自动刷新'}
                </div>
              </div>
            )}
          </Card>

          <Card className="soft-card" bordered={false} title="Agent 执行轨迹" style={{ marginTop: 14 }}>
            {(timeline.runs || []).length ? (
              (timeline.runs || []).map((run) => (
                <Card
                  key={run.id}
                  type="inner"
                  size="small"
                  style={{ marginBottom: 10 }}
                  title={
                    <Space size={8}>
                      <Tag color={run.status === 'success' ? 'green' : 'red'}>{run.status}</Tag>
                      <Text style={{ fontSize: 12 }}>{run.trace_id}</Text>
                    </Space>
                  }
                  extra={<Text type="secondary" style={{ fontSize: 12 }}>{run.latency_ms} ms</Text>}
                >
                  <List
                    size="small"
                    dataSource={run.steps || []}
                    renderItem={(step) => (
                      <List.Item>
                        <Space size={8} style={{ width: '100%', justifyContent: 'space-between' }}>
                          <Space size={6}>
                            <Tag bordered={false} color="blue">
                              {step.agent}
                            </Tag>
                            <Text style={{ fontSize: 12.5 }}>{step.status}</Text>
                          </Space>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {step.latency_ms} ms · {step.tokens || 0} tok
                          </Text>
                        </Space>
                      </List.Item>
                    )}
                  />
                </Card>
              ))
            ) : (
              <Empty description="还没有执行记录" image={Empty.PRESENTED_IMAGE_SIMPLE} />
            )}
          </Card>
        </Col>
      </Row>

      <Modal
        title="采纳 AI 方案"
        open={adoptOpen}
        onCancel={() => setAdoptOpen(false)}
        onOk={() => adoptForm.submit()}
        confirmLoading={acting}
        okText="确认采纳并路由"
        destroyOnClose
      >
        <Paragraph type="secondary">
          采纳后会写回分类结果、记录采纳反馈（进入飞轮数据集），并按「业务线 + 问题类别 → 角色」映射自动派单。
        </Paragraph>
        <Form form={adoptForm} layout="vertical" onFinish={adopt}>
          <Form.Item name="note" label="操作备注（可选）">
            <Input.TextArea rows={3} placeholder="例如：已按方案引导用户升级到 5.4.0" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="驳回 AI 方案"
        open={rejectOpen}
        onCancel={() => setRejectOpen(false)}
        onOk={() => rejectForm.submit()}
        confirmLoading={acting}
        okText="提交驳回"
        destroyOnClose
      >
        <Form form={rejectForm} layout="vertical" onFinish={reject}>
          <Form.Item name="reason" label="驳回原因" rules={[{ required: true, message: '请填写原因' }]}>
            <Input.TextArea rows={3} placeholder="例如：分类错了，实际是内容缺失不是崩溃" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="关单并交给闭环链路"
        open={closeOpen}
        onCancel={() => setCloseOpen(false)}
        onOk={() => closeForm.submit()}
        confirmLoading={acting}
        okText="确认关单"
        destroyOnClose
      >
        <Paragraph type="secondary">
          解决说明会被 Agent 用来判断「是否真正解决」：真正解决 → 沉淀成历史工单经验；没解决 → 生成安抚与转人工话术。不写说明会按「无法判定」处理。
        </Paragraph>
        <Form form={closeForm} layout="vertical" onFinish={closeTicket}>
          <Form.Item name="resolution" label="解决说明">
            <Input.TextArea
              rows={4}
              placeholder="例如：已指导升级到 5.4.0，用户复测十几次均正常，确认已解决"
            />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
