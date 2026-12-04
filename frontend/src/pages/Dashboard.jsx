import React, { useCallback, useEffect, useState } from 'react'
import { Card, Col, Empty, Row, Segmented, Space, Table, Tag, Tooltip, Typography, message } from 'antd'
import { api, fmtTime } from '../api'

const { Text } = Typography

function Kpi({ label, value, foot, accent }) {
  return (
    <Card className={`stat-card ${accent ? 'accent' : ''}`} bordered={false} bodyStyle={{ padding: '16px 18px' }}>
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {foot && <div className="stat-foot">{foot}</div>}
    </Card>
  )
}

function Trend({ series }) {
  if (!series || !series.length) return null
  const w = 620
  const h = 132
  const max = Math.max(1, ...series.map((s) => Math.max(s.created, s.closed)))
  const stepX = series.length > 1 ? w / (series.length - 1) : w
  const path = (key) =>
    series
      .map((s, i) => `${i === 0 ? 'M' : 'L'}${(i * stepX).toFixed(1)},${(h - (s[key] / max) * (h - 18)).toFixed(1)}`)
      .join(' ')
  return (
    <svg viewBox={`0 0 ${w} ${h}`} style={{ width: '100%', height: 150 }}>
      <defs>
        <linearGradient id="gCreate" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#2f54eb" stopOpacity="0.28" />
          <stop offset="100%" stopColor="#2f54eb" stopOpacity="0" />
        </linearGradient>
      </defs>
      {[0.25, 0.5, 0.75].map((r) => (
        <line key={r} x1="0" x2={w} y1={h * r} y2={h * r} stroke="#eef1f8" strokeWidth="1" />
      ))}
      <path d={`${path('created')} L${w},${h} L0,${h} Z`} fill="url(#gCreate)" />
      <path d={path('created')} stroke="#2f54eb" strokeWidth="2.2" fill="none" />
      <path d={path('closed')} stroke="#22c55e" strokeWidth="2" strokeDasharray="5 4" fill="none" />
      {series.map((s, i) => (
        <g key={s.date}>
          <circle cx={i * stepX} cy={h - (s.created / max) * (h - 18)} r="2.6" fill="#2f54eb" />
          <circle cx={i * stepX} cy={h - (s.closed / max) * (h - 18)} r="2.2" fill="#22c55e" />
        </g>
      ))}
    </svg>
  )
}

export default function Dashboard() {
  const [overview, setOverview] = useState(null)
  const [agents, setAgents] = useState([])
  const [recent, setRecent] = useState({ runs: [], tickets: [] })
  const [days, setDays] = useState(7)
  const [live, setLive] = useState(true)

  const load = useCallback(async () => {
    try {
      const [o, a, r] = await Promise.all([
        api.get(`/dashboard/overview?days=${days}`),
        api.get('/dashboard/agents'),
        api.get('/dashboard/recent?limit=8'),
      ])
      setOverview(o)
      setAgents(a.items || [])
      setRecent(r)
    } catch (e) {
      message.error(e.message)
    }
  }, [days])

  useEffect(() => {
    load()
  }, [load])

  useEffect(() => {
    if (!live) return undefined
    const timer = setInterval(load, 6000)
    return () => clearInterval(timer)
  }, [live, load])

  const t = overview?.tickets
  const runs = overview?.runs
  const ai = t?.ai

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">处理总览</h2>
          <div className="page-sub">五 Agent 实时状态、采纳率与耗时，一屏看清 AI 在替你干多少活</div>
        </div>
        <Space>
          <Segmented
            options={[
              { label: '7 天', value: 7 },
              { label: '14 天', value: 14 },
              { label: '30 天', value: 30 },
            ]}
            value={days}
            onChange={setDays}
          />
          <Segmented
            options={[
              { label: '实时', value: true },
              { label: '暂停', value: false },
            ]}
            value={live}
            onChange={setLive}
          />
        </Space>
      </div>

      <Row gutter={[14, 14]}>
        <Col xs={24} sm={12} xl={6}>
          <Kpi
            accent
            label="工单总量"
            value={t?.total ?? '—'}
            foot={`今日新增 ${t?.today_created ?? 0} · 今日关单 ${t?.today_closed ?? 0}`}
          />
        </Col>
        <Col xs={24} sm={12} xl={6}>
          <Kpi
            label="AI 完成分析"
            value={t?.ai?.done ?? '—'}
            foot={`排队 ${ai?.queued ?? 0} · 分析中 ${ai?.processing ?? 0} · 失败 ${ai?.failed ?? 0}`}
          />
        </Col>
        <Col xs={24} sm={12} xl={6}>
          <Kpi
            label="卡片采纳率"
            value={`${((ai?.adopt_rate ?? 0) * 100).toFixed(1)}%`}
            foot={`已采纳 ${ai?.adopted ?? 0} · 需人工 ${ai?.needs_human ?? 0}`}
          />
        </Col>
        <Col xs={24} sm={12} xl={6}>
          <Kpi
            label="平均耗时 / P95"
            value={`${ai?.avg_latency_ms ?? 0} ms`}
            foot={`P95 ${ai?.p95_latency_ms ?? 0} ms · tokens ${ai?.tokens ?? 0}`}
          />
        </Col>
      </Row>

      <Row gutter={[14, 14]} style={{ marginTop: 14 }}>
        <Col xs={24} xl={15}>
          <Card
            className="soft-card"
            bordered={false}
            title="Agent 实时状态"
            extra={
              <Space size={6}>
                <span className="pulse" />
                <Text type="secondary" style={{ fontSize: 12 }}>
                  链路成功率 {runs ? `${(runs.success_rate * 100).toFixed(1)}%` : '—'} · 运行中 {runs?.running ?? 0}
                </Text>
              </Space>
            }
          >
            <Row gutter={[12, 12]}>
              {agents.map((a) => (
                <Col xs={24} sm={12} lg={8} key={a.agent}>
                  <div className="agent-card">
                    <div className="agent-name">
                      <span>{a.label}</span>
                      <Tooltip title={a.status === 'idle' ? '暂无处理记录' : `成功率 ${(a.success_rate * 100).toFixed(1)}%`}>
                        <span className={`pulse ${a.status === 'idle' ? 'idle' : ''}`} />
                      </Tooltip>
                    </div>
                    <div className="agent-metrics">
                      <div className="m">
                        <b>{a.total}</b>
                        <span>处理量</span>
                      </div>
                      <div className="m">
                        <b>{a.avg_latency_ms}</b>
                        <span>平均 ms</span>
                      </div>
                      <div className="m">
                        <b>{a.p95_latency_ms}</b>
                        <span>P95 ms</span>
                      </div>
                    </div>
                    <div style={{ marginTop: 8, fontSize: 12, color: '#64748b' }}>
                      最近：{a.last_at ? fmtTime(a.last_at) : '—'}
                    </div>
                  </div>
                </Col>
              ))}
            </Row>
          </Card>
        </Col>
        <Col xs={24} xl={9}>
          <Card className="soft-card" bordered={false} title={`近 ${days} 天吞吐`}>
            <Trend series={overview?.series} />
            <Space size={18} style={{ marginTop: 6 }}>
              <span className="kanban-hint">
                <i className="legend-dot" style={{ background: '#2f54eb' }} />
                新建
              </span>
              <span className="kanban-hint">
                <i className="legend-dot" style={{ background: '#22c55e' }} />
                关单
              </span>
            </Space>
            <div style={{ marginTop: 14, display: 'flex', gap: 18 }}>
              {t?.by_status?.map((s) => (
                <div key={s.status}>
                  <div style={{ fontSize: 16, fontWeight: 650 }}>{s.count}</div>
                  <div style={{ fontSize: 11.5, color: '#64748b' }}>{s.label}</div>
                </div>
              ))}
            </div>
          </Card>
        </Col>
      </Row>

      <Row gutter={[14, 14]} style={{ marginTop: 14 }}>
        <Col xs={24} xl={14}>
          <Card className="soft-card" bordered={false} title="最新处理记录">
            <Table
              size="small"
              rowKey="id"
              pagination={false}
              dataSource={recent.runs || []}
              locale={{ emptyText: <Empty description="还没有 Agent 运行记录" /> }}
              columns={[
                {
                  title: '工单号',
                  dataIndex: 'ticket_no',
                  render: (v) => <Text strong>{v || '—'}</Text>,
                },
                {
                  title: '链路',
                  dataIndex: 'chain',
                  width: 96,
                  render: (v) => <Tag color={v === 'closure' ? 'purple' : 'blue'}>{v}</Tag>,
                },
                {
                  title: '当前 Agent',
                  dataIndex: 'current_agent',
                  width: 110,
                },
                {
                  title: '步骤',
                  dataIndex: 'steps_count',
                  width: 64,
                },
                {
                  title: '状态',
                  dataIndex: 'status',
                  width: 90,
                  render: (v) => (
                    <Tag color={v === 'success' ? 'green' : v === 'failed' ? 'red' : 'gold'}>{v}</Tag>
                  ),
                },
                {
                  title: '耗时',
                  dataIndex: 'latency_ms',
                  width: 88,
                  render: (v) => `${v || 0} ms`,
                },
                {
                  title: '时间',
                  dataIndex: 'created_at',
                  width: 132,
                  render: fmtTime,
                },
              ]}
            />
          </Card>
        </Col>
        <Col xs={24} xl={10}>
          <Card className="soft-card" bordered={false} title="最近更新的工单">
            {(recent.tickets || []).map((tk) => (
              <div
                key={tk.ticket_no}
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  gap: 10,
                  padding: '9px 0',
                  borderBottom: '1px dashed #e6eaf3',
                }}
              >
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontWeight: 600, fontSize: 13, color: '#0f172a', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                    {tk.title}
                  </div>
                  <div style={{ fontSize: 11.5, color: '#64748b' }}>
                    {tk.ticket_no} · {tk.ai_business_line || '未分类'}
                  </div>
                </div>
                <Tag color={tk.ai_status === 'done' ? 'green' : tk.ai_status === 'failed' ? 'red' : 'gold'}>
                  {tk.ai_status}
                </Tag>
              </div>
            ))}
          </Card>
        </Col>
      </Row>
    </div>
  )
}
