import React, { useCallback, useEffect, useMemo, useState } from 'react'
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
  Tooltip,
  message,
} from 'antd'
import { PlusOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { api, AI_STATUS_META, fmtTime, qs, STATUS_META } from '../api'

const { TextArea } = Input

export default function Tickets() {
  const navigate = useNavigate()
  const [rows, setRows] = useState([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(10)
  const [loading, setLoading] = useState(false)
  const [filters, setFilters] = useState({ status: '', keyword: '', ai_needs_human: '' })
  const [meta, setMeta] = useState(null)
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [form] = Form.useForm()

  useEffect(() => {
    api.get('/meta').then(setMeta).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get(
        `/tickets${qs({
          page,
          page_size: pageSize,
          status: filters.status,
          keyword: filters.keyword,
          ai_needs_human: filters.ai_needs_human,
        })}`,
      )
      setRows(res.items || [])
      setTotal(res.total || 0)
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [page, pageSize, filters])

  useEffect(() => {
    load()
  }, [load])

  const createTicket = async (values) => {
    setSaving(true)
    try {
      const created = await api.post('/tickets', values)
      message.success(`工单 ${created.ticket_no || ''} 已创建，AI 分析已进入队列`)
      setOpen(false)
      form.resetFields()
      load()
    } catch (e) {
      message.error(e.message)
    } finally {
      setSaving(false)
    }
  }

  const statusOptions = useMemo(() => meta?.statuses || [], [meta])

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">工单中心</h2>
          <div className="page-sub">
            创建即返回，AI 在后台接力；列表里可直接看到分类结论与置信度
          </div>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setOpen(true)}>
            新建工单
          </Button>
        </Space>
      </div>

      <Card className="soft-card" bordered={false} bodyStyle={{ padding: 16 }}>
        <Row gutter={10} style={{ marginBottom: 14 }}>
          <Col xs={24} md={8}>
            <Input
              allowClear
              prefix={<SearchOutlined />}
              placeholder="搜索工单号 / 标题 / 内容"
              value={filters.keyword}
              onChange={(e) => {
                setPage(1)
                setFilters((f) => ({ ...f, keyword: e.target.value }))
              }}
            />
          </Col>
          <Col xs={12} md={5}>
            <Select
              allowClear
              style={{ width: '100%' }}
              placeholder="状态"
              options={statusOptions}
              value={filters.status || undefined}
              onChange={(v) => {
                setPage(1)
                setFilters((f) => ({ ...f, status: v || '' }))
              }}
            />
          </Col>
          <Col xs={12} md={5}>
            <Select
              allowClear
              style={{ width: '100%' }}
              placeholder="AI 建议转人工"
              options={[
                { value: 'true', label: '仅看需人工介入' },
                { value: 'false', label: '仅看可自动处理' },
              ]}
              value={filters.ai_needs_human || undefined}
              onChange={(v) => {
                setPage(1)
                setFilters((f) => ({ ...f, ai_needs_human: v || '' }))
              }}
            />
          </Col>
        </Row>

        <Table
          rowKey="ticket_no"
          size="middle"
          loading={loading}
          dataSource={rows}
          onRow={(record) => ({ onClick: () => navigate(`/tickets/${record.ticket_no}`), style: { cursor: 'pointer' } })}
          pagination={{
            current: page,
            pageSize,
            total,
            showSizeChanger: true,
            showTotal: (n) => `共 ${n} 条`,
            onChange: (p, ps) => {
              setPage(p)
              setPageSize(ps)
            },
          }}
          columns={[
            {
              title: '工单',
              dataIndex: 'title',
              render: (_, r) => (
                <div className="ticket-title-cell">
                  <span className="t">{r.title}</span>
                  <span className="n">{r.ticket_no}</span>
                </div>
              ),
            },
            {
              title: '状态',
              dataIndex: 'status',
              width: 100,
              render: (v) => <Tag color={STATUS_META[v]?.color}>{STATUS_META[v]?.text || v}</Tag>,
            },
            {
              title: 'AI 分类',
              width: 190,
              render: (_, r) => {
                if (r.ai_status !== 'done') {
                  return <Tag color={AI_STATUS_META[r.ai_status]?.color}>{AI_STATUS_META[r.ai_status]?.text}</Tag>
                }
                const line = r.business_line_label || r.ai_business_line_label
                const problem = r.problem_type_label || r.ai_problem_type_label
                return (
                  <Space direction="vertical" size={2}>
                    <span style={{ fontSize: 12.5 }}>{line || '—'}</span>
                    <Tag color="blue" bordered={false}>
                      {problem || '—'}
                    </Tag>
                    {!r.ai_adopted && <Tag color="gold" bordered={false} style={{ fontSize: 11 }}>待采纳</Tag>}
                  </Space>
                )
              },
            },
            {
              title: '置信度',
              dataIndex: 'ai_confidence',
              width: 110,
              render: (v, r) =>
                r.ai_status === 'done' ? (
                  <Tooltip title={r.ai_need_human ? 'AI 建议转人工' : 'AI 认为可自动处理'}>
                    <Tag color={v >= 0.6 ? (r.ai_need_human ? 'orange' : 'green') : 'red'}>
                      {(v * 100).toFixed(0)}%
                    </Tag>
                  </Tooltip>
                ) : (
                  '—'
                ),
            },
            {
              title: '采纳',
              dataIndex: 'ai_adopted',
              width: 84,
              render: (v) => (v ? <Tag color="green">已采纳</Tag> : <span style={{ color: '#94a3b8' }}>—</span>),
            },
            { title: '优先级', dataIndex: 'priority', width: 90 },
            { title: '更新时间', dataIndex: 'updated_at', width: 150, render: fmtTime },
          ]}
        />
      </Card>

      <Modal
        title="新建工单"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={saving}
        okText="提交并触发 AI"
        width={640}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={createTicket} initialValues={{ source: 'app', priority: 'normal' }}>
          <Form.Item name="title" label="标题" rules={[{ required: true, message: '请输入标题' }]}>
            <Input placeholder="例如：升级后拍照搜题一打开就闪退" maxLength={120} showCount />
          </Form.Item>
          <Form.Item name="content" label="问题描述" rules={[{ required: true, message: '请输入问题描述' }]}>
            <TextArea rows={4} placeholder="用户原话、机型、版本、复现步骤尽量完整" maxLength={2000} showCount />
          </Form.Item>
          <Row gutter={12}>
            <Col span={8}>
              <Form.Item name="source" label="来源">
                <Select options={meta?.sources || []} />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="priority" label="优先级">
                <Select options={meta?.priorities || []} />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="reporter_name" label="报障人">
                <Input placeholder="可选" />
              </Form.Item>
            </Col>
          </Row>
          <Row gutter={12}>
            <Col span={8}>
              <Form.Item name="device_model" label="设备型号">
                <Select
                  allowClear
                  options={(meta?.device_models || []).map((d) => ({ value: d.code, label: d.name }))}
                />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="app_version" label="App 版本">
                <Select
                  allowClear
                  options={(meta?.app_versions || []).map((d) => ({ value: d.code, label: d.name }))}
                />
              </Form.Item>
            </Col>
            <Col span={8}>
              <Form.Item name="reporter_contact" label="联系方式">
                <Input placeholder="可选" />
              </Form.Item>
            </Col>
          </Row>
        </Form>
      </Modal>
    </div>
  )
}
