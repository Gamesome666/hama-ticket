import React, { useCallback, useEffect, useState } from 'react'
import {
  Button,
  Card,
  Col,
  Form,
  Input,
  Modal,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { PlusOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import { api, fmtTime, qs } from '../api'

const { Text, Paragraph } = Typography
const { TextArea } = Input

const DOC_TYPES = [
  { value: 'business_doc', label: '业务文档' },
  { value: 'user_supplement', label: '用户补充信息' },
  { value: 'history_case', label: '历史工单经验' },
]

export default function Knowledge({ user }) {
  const canWrite = ['admin', 'content_ops'].includes(user?.role)
  const [meta, setMeta] = useState(null)
  const [docs, setDocs] = useState({ items: [], total: 0 })
  const [stats, setStats] = useState(null)
  const [docType, setDocType] = useState('')
  const [keyword, setKeyword] = useState('')
  const [loading, setLoading] = useState(false)
  const [open, setOpen] = useState(false)
  const [form] = Form.useForm()
  const [query, setQuery] = useState('')
  const [hits, setHits] = useState(null)
  const [searching, setSearching] = useState(false)
  const [detail, setDetail] = useState(null)

  useEffect(() => {
    api.get('/meta').then(setMeta).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [list, st] = await Promise.all([
        api.get(`/knowledge/docs${qs({ doc_type: docType, keyword, page_size: 50 })}`),
        api.get('/knowledge/stats'),
      ])
      setDocs(list)
      setStats(st)
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [docType, keyword])

  useEffect(() => {
    load()
  }, [load])

  const createDoc = async (values) => {
    try {
      await api.post('/knowledge/docs', values)
      message.success('文档已入库并重建向量索引')
      setOpen(false)
      form.resetFields()
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const search = async () => {
    if (!query.trim()) return
    setSearching(true)
    try {
      setHits(await api.get(`/knowledge/search${qs({ q: query.trim(), top_k: 8 })}`))
    } catch (e) {
      message.error(e.message)
    } finally {
      setSearching(false)
    }
  }

  const openDoc = async (id) => {
    try {
      setDetail(await api.get(`/knowledge/docs/${id}`))
    } catch (e) {
      message.error(e.message)
    }
  }

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">知识库</h2>
          <div className="page-sub">
            三路语料：业务文档 0.2 · 用户补充信息 0.5 · 历史工单经验 0.3，切片后进向量库，召回后再精排
          </div>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          {canWrite && (
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => {
                form.resetFields()
                form.setFieldsValue({ doc_type: 'business_doc', quality: 0.9 })
                setOpen(true)
              }}
            >
              新增文档
            </Button>
          )}
        </Space>
      </div>

      <Row gutter={[14, 14]}>
        <Col xs={24} xl={16}>
          <Card className="soft-card" bordered={false}>
            <Space style={{ marginBottom: 12 }} wrap>
              <Select
                allowClear
                placeholder="文档类型"
                style={{ width: 170 }}
                value={docType || undefined}
                onChange={(v) => setDocType(v || '')}
                options={DOC_TYPES}
              />
              <Input.Search
                allowClear
                placeholder="按标题 / 正文搜索"
                style={{ width: 240 }}
                onSearch={setKeyword}
              />
              <Text type="secondary" style={{ fontSize: 12 }}>
                共 {docs.total} 篇 · 切片 {stats?.chunks ?? 0} 段
              </Text>
            </Space>
            <Table
              rowKey="id"
              size="middle"
              loading={loading}
              dataSource={docs.items}
              onRow={(r) => ({ onClick: () => openDoc(r.id), style: { cursor: 'pointer' } })}
              pagination={{ pageSize: 10, showTotal: (n) => `共 ${n} 条` }}
              columns={[
                {
                  title: '标题',
                  dataIndex: 'title',
                  render: (v, r) => (
                    <div className="ticket-title-cell">
                      <span className="t">{v}</span>
                      <span className="n">{r.business_line || '通用'}</span>
                    </div>
                  ),
                },
                {
                  title: '类型',
                  dataIndex: 'doc_type',
                  width: 130,
                  render: (v) => {
                    const item = DOC_TYPES.find((x) => x.value === v)
                    return <Tag color={v === 'history_case' ? 'green' : v === 'user_supplement' ? 'orange' : 'blue'}>{item?.label || v}</Tag>
                  },
                },
                { title: '切片', dataIndex: 'chunk_count', width: 70 },
                { title: '质量', dataIndex: 'quality', width: 80, render: (v) => (v ? v.toFixed(2) : '—') },
                { title: '更新时间', dataIndex: 'updated_at', width: 150, render: fmtTime },
              ]}
            />
          </Card>
        </Col>
        <Col xs={24} xl={8}>
          <Card
            className="soft-card"
            bordered={false}
            title={
              <Space>
                <SearchOutlined style={{ color: '#2f54eb' }} />
                混合检索试算
              </Space>
            }
          >
            <Input.Search
              placeholder="输入用户问题，看召回什么"
              enterButton="检索"
              loading={searching}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onSearch={search}
            />
            {hits && (
              <div style={{ marginTop: 12 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  模式：{hits.mode} · 返回 {hits.items?.length || 0} 条
                </Text>
                {(hits.items || []).map((h, i) => (
                  <div key={`${h.doc_id}-${i}`} className="evidence-row" style={{ flexDirection: 'column', gap: 2 }}>
                    <Space size={6}>
                      <Tag color="blue" bordered={false}>
                        {h.doc_type_label || h.doc_type}
                      </Tag>
                      <span style={{ fontWeight: 600 }}>{h.title}</span>
                    </Space>
                    <span style={{ color: '#64748b' }}>{(h.snippet || '').slice(0, 110)}</span>
                    <Text type="secondary" style={{ fontSize: 11.5 }}>
                      score {typeof h.score === 'number' ? h.score.toFixed(3) : h.score}
                    </Text>
                  </div>
                ))}
              </div>
            )}
          </Card>

          <Card className="soft-card" bordered={false} title="向量库状态" style={{ marginTop: 14 }}>
            {stats ? (
              <>
                {(stats.by_type || []).map((t) => (
                  <div key={t.code} className="evidence-row" style={{ justifyContent: 'space-between' }}>
                    <span>{t.label}</span>
                    <span style={{ color: '#94a3b8' }}>{t.count}</span>
                  </div>
                ))}
                <Text type="secondary" style={{ fontSize: 12, display: 'block', marginTop: 8 }}>
                  后端 {stats.vector_store?.backend || 'memory'} · 维度 {stats.vector_store?.dim || '—'} · 条目{' '}
                  {stats.vector_store?.entries ?? '—'}
                </Text>
              </>
            ) : (
              <Text type="secondary">加载中…</Text>
            )}
          </Card>
        </Col>
      </Row>

      <Modal
        title="新增知识文档"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        width={680}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={createDoc}>
          <Form.Item name="title" label="标题" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Row gutter={12}>
            <Col span={8}>
              <Form.Item name="doc_type" label="类型" rules={[{ required: true }]}>
                <Select options={DOC_TYPES} />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="business_line" label="业务线">
                <Select
                  allowClear
                  options={(meta?.business_lines || []).map((x) => ({ value: x.code, label: x.name }))}
                />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="problem_type" label="问题类别">
                <Select
                  allowClear
                  options={(meta?.problem_types || []).map((x) => ({ value: x.code, label: x.name }))}
                />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="content" label="正文（自动切片 500 字 / 重叠 50）" rules={[{ required: true }]}>
            <TextArea rows={8} showCount maxLength={20000} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={detail?.title || '文档详情'}
        open={!!detail}
        onCancel={() => setDetail(null)}
        footer={null}
        width={720}
      >
        {detail && (
          <>
            <Space size={8} style={{ marginBottom: 10 }}>
              <Tag color="blue">{detail.doc_type_label || detail.doc_type}</Tag>
              <Tag>{detail.business_line_label || detail.business_line || '通用'}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {detail.chunk_count} 段 · 更新 {fmtTime(detail.updated_at)}
              </Text>
            </Space>
            <Paragraph style={{ whiteSpace: 'pre-wrap', maxHeight: 360, overflow: 'auto' }}>
              {detail.content}
            </Paragraph>
            <div className="ai-block-title">切片预览</div>
            {(detail.chunks || []).slice(0, 6).map((c) => (
              <div key={c.id} className="evidence-row" style={{ flexDirection: 'column', gap: 2 }}>
                <Text type="secondary" style={{ fontSize: 11.5 }}>
                  #{c.chunk_index} · {c.token_len} 字
                </Text>
                <span>{(c.text || '').slice(0, 140)}</span>
              </div>
            ))}
          </>
        )}
      </Modal>
    </div>
  )
}
