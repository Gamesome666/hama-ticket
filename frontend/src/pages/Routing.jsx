import React, { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Form,
  InputNumber,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { DeleteOutlined, ExperimentOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { api } from '../api'

const { Text } = Typography

export default function Routing() {
  const [meta, setMeta] = useState(null)
  const [rows, setRows] = useState([])
  const [loading, setLoading] = useState(false)
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState(null)
  const [simulate, setSimulate] = useState({ business_line: '', problem_type: '', needs_human: false })
  const [simResult, setSimResult] = useState(null)
  const [form] = Form.useForm()

  useEffect(() => {
    api.get('/meta').then(setMeta).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get('/routing/rules')
      setRows(res.items || [])
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  const blOptions = [
    { value: '*', label: '全部业务线' },
    ...(meta?.business_lines || []).map((x) => ({ value: x.code, label: x.name })),
  ]
  const ptOptions = [
    { value: '*', label: '全部问题' },
    ...(meta?.problem_types || []).map((x) => ({ value: x.code, label: x.name })),
  ]

  const save = async (values) => {
    try {
      if (editing) {
        await api.patch(`/routing/rules/${editing.id}`, values)
        message.success('规则已更新')
      } else {
        await api.post('/routing/rules', values)
        message.success('规则已新增')
      }
      setOpen(false)
      setEditing(null)
      form.resetFields()
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const remove = async (row) => {
    try {
      await api.del(`/routing/rules/${row.id}`)
      message.success('规则已删除')
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const toggle = async (row, enabled) => {
    try {
      await api.patch(`/routing/rules/${row.id}`, { enabled })
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const runSimulate = async () => {
    try {
      const res = await api.post('/routing/simulate', simulate)
      setSimResult(res)
    } catch (e) {
      message.error(e.message)
    }
  }

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">派单规则</h2>
          <div className="page-sub">
            确定性状态机：业务线 + 问题类别 → 角色 → 当班的人。AI 只负责读懂内容，不负责决定派给谁
          </div>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => {
              setEditing(null)
              form.resetFields()
              form.setFieldsValue({ business_line: '*', problem_type: '*', priority: 100, enabled: true })
              setOpen(true)
            }}
          >
            新增规则
          </Button>
        </Space>
      </div>

      <Row gutter={[14, 14]}>
        <Col xs={24} xl={16}>
          <Card className="soft-card" bordered={false} title="角色映射表">
            <Table
              rowKey="id"
              size="middle"
              loading={loading}
              dataSource={rows}
              pagination={{ pageSize: 12, showTotal: (n) => `共 ${n} 条` }}
              columns={[
                {
                  title: '业务线',
                  dataIndex: 'business_line_label',
                  width: 140,
                  render: (v, r) => <Tag color={r.business_line === '*' ? 'default' : 'geekblue'}>{v}</Tag>,
                },
                {
                  title: '问题类别',
                  dataIndex: 'problem_type_label',
                  width: 150,
                  render: (v, r) => <Tag color={r.problem_type === '*' ? 'default' : 'blue'}>{v}</Tag>,
                },
                { title: '目标角色', dataIndex: 'target_role_label', width: 110 },
                { title: '目标团队', dataIndex: 'target_team', width: 140 },
                { title: '优先级', dataIndex: 'priority', width: 84 },
                {
                  title: '启用',
                  dataIndex: 'enabled',
                  width: 80,
                  render: (v, r) => <Switch size="small" checked={v} onChange={(c) => toggle(r, c)} />,
                },
                {
                  title: '操作',
                  width: 120,
                  render: (_, row) => (
                    <Space size={2}>
                      <Button
                        type="link"
                        size="small"
                        onClick={() => {
                          setEditing(row)
                          form.setFieldsValue({
                            business_line: row.business_line,
                            problem_type: row.problem_type,
                            target_role: row.target_role,
                            target_team: row.target_team,
                            priority: row.priority,
                            enabled: row.enabled,
                          })
                          setOpen(true)
                        }}
                      >
                        编辑
                      </Button>
                      <Popconfirm title="删除该规则？" onConfirm={() => remove(row)}>
                        <Button type="link" danger size="small" icon={<DeleteOutlined />} />
                      </Popconfirm>
                    </Space>
                  ),
                },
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
                <ExperimentOutlined style={{ color: '#2f54eb' }} />
                规则试算
              </Space>
            }
          >
            <Space direction="vertical" style={{ width: '100%' }} size={10}>
              <Select
                style={{ width: '100%' }}
                value={simulate.business_line || undefined}
                placeholder="业务线"
                options={(meta?.business_lines || []).map((x) => ({ value: x.code, label: x.name }))}
                onChange={(v) => setSimulate((s) => ({ ...s, business_line: v }))}
              />
              <Select
                style={{ width: '100%' }}
                value={simulate.problem_type || undefined}
                placeholder="问题类别"
                options={(meta?.problem_types || []).map((x) => ({ value: x.code, label: x.name }))}
                onChange={(v) => setSimulate((s) => ({ ...s, problem_type: v }))}
              />
              <Space>
                <Text type="secondary">AI 建议转人工</Text>
                <Switch
                  size="small"
                  checked={simulate.needs_human}
                  onChange={(v) => setSimulate((s) => ({ ...s, needs_human: v }))}
                />
              </Space>
              <Button type="primary" block onClick={runSimulate}>
                试算一次
              </Button>
            </Space>

            {simResult && (
              <div style={{ marginTop: 16 }}>
                {simResult.needs_human ? (
                  <Alert type="warning" showIcon message="该组合需要人工介入（无规则命中或当天无人值班）" />
                ) : (
                  <Descriptions size="small" column={1} bordered>
                    <Descriptions.Item label="命中角色">
                      {simResult.target_role_label || simResult.target_role || '—'}
                    </Descriptions.Item>
                    <Descriptions.Item label="目标团队">{simResult.target_team || '—'}</Descriptions.Item>
                    <Descriptions.Item label="当班人">
                      {simResult.candidates?.length
                        ? simResult.candidates.map((c) => c.display_name).join('、')
                        : '当天无排班'}
                    </Descriptions.Item>
                    <Descriptions.Item label="说明">{simResult.reason || '—'}</Descriptions.Item>
                  </Descriptions>
                )}
              </div>
            )}
          </Card>
        </Col>
      </Row>

      <Modal
        title={editing ? '编辑规则' : '新增规则'}
        open={open}
        onCancel={() => {
          setOpen(false)
          setEditing(null)
        }}
        onOk={() => form.submit()}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={save}>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="business_line" label="业务线">
                <Select options={blOptions} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="problem_type" label="问题类别">
                <Select options={ptOptions} />
              </Form.Item>
            </Col>
          </Row>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="target_role" label="目标角色" rules={[{ required: true }]}>
                <Select options={(meta?.roles || []).map((r) => ({ value: r.value, label: r.label }))} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="target_team" label="目标团队" rules={[{ required: true }]}>
                <Select
                  showSearch
                  options={[...new Set(rows.map((r) => r.target_team))]
                    .filter(Boolean)
                    .map((t) => ({ value: t, label: t }))}
                />
              </Form.Item>
            </Col>
          </Row>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="priority" label="优先级（小的先命中）">
                <InputNumber min={1} max={999} style={{ width: '100%' }} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="enabled" label="启用" valuePropName="checked">
                <Switch />
              </Form.Item>
            </Col>
          </Row>
        </Form>
      </Modal>
    </div>
  )
}
