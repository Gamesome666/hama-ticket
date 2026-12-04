import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Card, Col, Empty, Input, Row, Space, Spin, Tag, Typography, message } from 'antd'
import { api } from '../api'

const { Text } = Typography

const TYPE_COLORS = {
  business_line: '#5b8ff9',
  problem_category: '#f6bd16',
  function_module: '#5ad8a6',
  device_model: '#945fb9',
  app_version: '#ff9845',
  solution_pattern: '#e8684a',
}

const W = 900
const H = 560

function layout(nodes, edges) {
  const pos = new Map()
  const groups = {}
  nodes.forEach((n) => {
    groups[n.type] = groups[n.type] || []
    groups[n.type].push(n)
  })
  const typeKeys = Object.keys(groups)
  typeKeys.forEach((type, ti) => {
    const list = groups[type]
    const angle0 = (ti / Math.max(1, typeKeys.length)) * Math.PI * 2
    const radius = 150 + (ti % 3) * 45
    list.forEach((n, i) => {
      const a = angle0 + (i / Math.max(1, list.length)) * 0.9
      pos.set(n.id, { x: W / 2 + Math.cos(a) * radius, y: H / 2 + Math.sin(a) * radius, vx: 0, vy: 0 })
    })
  })
  const idIndex = new Map(nodes.map((n, i) => [n.id, i]))
  const link = edges
    .map((e) => [pos.get(e.source), pos.get(e.target)])
    .filter(([a, b]) => a && b)

  for (let iter = 0; iter < 220; iter += 1) {
    const arr = [...pos.values()]
    for (let i = 0; i < arr.length; i += 1) {
      for (let j = i + 1; j < arr.length; j += 1) {
        const a = arr[i]
        const b = arr[j]
        let dx = a.x - b.x
        let dy = a.y - b.y
        let d2 = dx * dx + dy * dy
        if (d2 < 1) {
          dx = Math.random() - 0.5
          dy = Math.random() - 0.5
          d2 = 1
        }
        const f = 900 / d2
        const d = Math.sqrt(d2)
        a.vx += (dx / d) * f
        a.vy += (dy / d) * f
        b.vx -= (dx / d) * f
        b.vy -= (dy / d) * f
      }
    }
    link.forEach(([a, b]) => {
      const dx = b.x - a.x
      const dy = b.y - a.y
      const d = Math.sqrt(dx * dx + dy * dy) || 1
      const f = (d - 110) * 0.012
      a.vx += (dx / d) * f
      a.vy += (dy / d) * f
      b.vx -= (dx / d) * f
      b.vy -= (dy / d) * f
    })
    arr.forEach((p) => {
      p.vx += (W / 2 - p.x) * 0.0025
      p.vy += (H / 2 - p.y) * 0.0025
      p.x = Math.max(40, Math.min(W - 40, p.x + p.vx))
      p.y = Math.max(30, Math.min(H - 30, p.y + p.vy))
      p.vx *= 0.72
      p.vy *= 0.72
    })
  }
  return pos
}

export default function Graph() {
  const [graph, setGraph] = useState({ nodes: [], edges: [] })
  const [focus, setFocus] = useState('')
  const [loading, setLoading] = useState(true)
  const [insights, setInsights] = useState(null)
  const [hover, setHover] = useState(null)
  const [depth, setDepth] = useState(1)
  const [error, setError] = useState('')

  const load = useCallback(async (focusCode, depthValue) => {
    setLoading(true)
    setError('')
    try {
      const g = await api.get(`/ontology/graph?limit=160${focusCode ? `&focus=${encodeURIComponent(focusCode)}` : ''}`)
      setGraph({ nodes: g.nodes || [], edges: g.edges || [] })
      setDepth(depthValue)
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load('', 1)
    api
      .get('/ontology/insights')
      .then(setInsights)
      .catch(() => {})
  }, [load])

  const pos = useMemo(() => layout(graph.nodes, graph.edges), [graph])
  const nodeById = useMemo(() => new Map(graph.nodes.map((n) => [n.id, n])), [graph.nodes])

  const focusNode = (code) => {
    setFocus(code)
    load(code, 2)
  }

  const neighbours = useMemo(() => {
    if (!hover) return []
    return graph.edges
      .filter((e) => e.source === hover.id || e.target === hover.id)
      .map((e) => {
        const other = e.source === hover.id ? e.target : e.source
        return { relation: e.relation_label || e.relation, node: nodeById.get(other) }
      })
      .filter((x) => x.node)
      .slice(0, 12)
  }, [hover, graph.edges, nodeById])

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">知识图谱</h2>
          <div className="page-sub">
            业务本体 6 类实体 · 5 类关系，以问题类别为枢纽，「出现于」直连业务线，多跳看跨业务线反复出现的 Bug
          </div>
        </div>
        <Space>
          <Input.Search
            allowClear
            placeholder="聚焦实体 code，如 crash_on_launch"
            onSearch={(v) => {
              setFocus(v.trim())
              load(v.trim(), v.trim() ? 2 : 1)
            }}
            style={{ width: 260 }}
          />
        </Space>
      </div>

      <Row gutter={[14, 14]}>
        <Col xs={24} xl={17}>
          <Card
            className="soft-card"
            bordered={false}
            bodyStyle={{ padding: 0 }}
            title={
              <Space>
                <span>多跳子图</span>
                <Tag bordered={false}>{focus ? `聚焦 ${focus} · ${depth} 跳` : '全量视图'}</Tag>
                {loading && <Spin size="small" />}
              </Space>
            }
            extra={
              <Space size={10} wrap>
                {Object.entries(TYPE_COLORS).map(([type, color]) => (
                  <span key={type} className="kanban-hint">
                    <i className="legend-dot" style={{ background: color }} />
                    {type}
                  </span>
                ))}
              </Space>
            }
          >
            <div className="graph-canvas">
              {graph.nodes.length ? (
                <svg viewBox={`0 0 ${W} ${H}`} style={{ width: '100%', height: '100%' }}>
                  <defs>
                    <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="5" markerHeight="5" orient="auto">
                      <path d="M0,0 L10,5 L0,10 z" fill="rgba(148,163,184,0.55)" />
                    </marker>
                  </defs>
                  {graph.edges.map((e) => {
                    const a = pos.get(e.source)
                    const b = pos.get(e.target)
                    if (!a || !b) return null
                    const active = hover && (e.source === hover.id || e.target === hover.id)
                    return (
                      <g key={e.id}>
                        <line
                          x1={a.x}
                          y1={a.y}
                          x2={b.x}
                          y2={b.y}
                          stroke={active ? 'rgba(91,143,249,0.9)' : 'rgba(148,163,184,0.28)'}
                          strokeWidth={active ? 2 : 1}
                          markerEnd="url(#arrow)"
                        />
                        {active && (
                          <text
                            x={(a.x + b.x) / 2}
                            y={(a.y + b.y) / 2 - 4}
                            fill="#c7d2fe"
                            fontSize="10"
                            textAnchor="middle"
                          >
                            {e.relation_label}
                          </text>
                        )}
                      </g>
                    )
                  })}
                  {graph.nodes.map((n) => {
                    const p = pos.get(n.id)
                    if (!p) return null
                    const color = TYPE_COLORS[n.type] || '#94a3b8'
                    const r = n.type === 'problem_category' ? 11 : 8
                    const isHover = hover && hover.id === n.id
                    return (
                      <g
                        key={n.id}
                        transform={`translate(${p.x},${p.y})`}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={() => setHover(n)}
                        onMouseLeave={() => setHover(null)}
                        onClick={() => focusNode(n.code)}
                      >
                        <circle r={r + (isHover ? 3 : 0)} fill={color} opacity={isHover ? 1 : 0.88} />
                        <circle r={r + 5} fill="none" stroke={color} strokeOpacity={isHover ? 0.5 : 0.18} />
                        <text y={r + 14} fill="#cbd5e1" fontSize="10.5" textAnchor="middle">
                          {n.name}
                        </text>
                      </g>
                    )
                  })}
                </svg>
              ) : (
                <div style={{ height: '100%', display: 'grid', placeItems: 'center', color: '#94a3b8' }}>
                  {error || (loading ? '加载中…' : '暂无图数据')}
                </div>
              )}
            </div>
          </Card>
        </Col>
        <Col xs={24} xl={7}>
          <Card className="soft-card" bordered={false} title={hover ? hover.name : '关系探查'}>
            {hover ? (
              <>
                <Space size={6} wrap style={{ marginBottom: 10 }}>
                  <Tag color="blue" bordered={false}>
                    {hover.type_label || hover.type}
                  </Tag>
                  <Tag bordered={false}>{hover.status}</Tag>
                  <Tag bordered={false}>{hover.source}</Tag>
                  <Tag bordered={false}>提及 {hover.mention_count}</Tag>
                </Space>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  code: {hover.code}
                </Text>
                <div style={{ marginTop: 12 }}>
                  {neighbours.length ? (
                    neighbours.map((n) => (
                      <div key={`${n.relation}-${n.node.id}`} className="evidence-row">
                        <Tag bordered={false} color="geekblue" style={{ minWidth: 74, textAlign: 'center' }}>
                          {n.relation}
                        </Tag>
                        <span>{n.node.name}</span>
                      </div>
                    ))
                  ) : (
                    <Text type="secondary">该实体暂无关联</Text>
                  )}
                </div>
              </>
            ) : (
              <Empty description="把鼠标移到节点上看关系，点击节点看多跳子图" image={Empty.PRESENTED_IMAGE_SIMPLE} />
            )}
          </Card>

          <Card className="soft-card" bordered={false} title="本体洞察" style={{ marginTop: 14 }}>
            {insights ? (
              <>
                <div className="ai-block-title" style={{ marginTop: 0 }}>
                  跨业务线反复出现
                </div>
                {(insights.cross_line_problems || []).slice(0, 6).map((p) => (
                  <div key={p.problem_code} className="evidence-row">
                    <Tag color="volcano" bordered={false}>
                      {p.count} 条线
                    </Tag>
                    <div>
                      <div style={{ fontWeight: 600 }}>{p.problem_name}</div>
                      <div style={{ color: '#64748b' }}>{(p.business_lines || []).join(' · ')}</div>
                    </div>
                  </div>
                ))}
                <div className="ai-block-title">高频问题类别</div>
                {(insights.hot_problems || []).slice(0, 5).map((p) => (
                  <div key={p.code} className="evidence-row" style={{ justifyContent: 'space-between' }}>
                    <span>{p.name}</span>
                    <span style={{ color: '#94a3b8' }}>{p.mention_count}</span>
                  </div>
                ))}
                <Text type="secondary" style={{ fontSize: 12, display: 'block', marginTop: 10 }}>
                  图存储后端：{insights.backend} · 自动发现实体 {insights.auto_discovered}
                </Text>
              </>
            ) : (
              <Spin />
            )}
          </Card>
        </Col>
      </Row>
    </div>
  )
}
