import React, { useCallback, useEffect, useState } from 'react'
import {
  Button,
  Card,
  Col,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd'
import { DeleteOutlined, EditOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { api, fmtTime, qs } from '../api'

const { Text } = Typography

export default function Ontology({ user }) {
  const canWrite = ['admin', 'content_ops'].includes(user?.role)
  const [meta, setMeta] = useState(null)
  const [tab, setTab] = useState('entities')
  const [entities, setEntities] = useState({ items: [], total: 0 })
  const [relations, setRelations] = useState({ items: [], total: 0 })
  const [types, setTypes] = useState({ entity_types: [], relation_types: [] })
  const [audits, setAudits] = useState({ items: [], total: 0 })
  const [typeFilter, setTypeFilter] = useState('problem_category')
  const [keyword, setKeyword] = useState('')
  const [loading, setLoading] = useState(false)
  const [entityModal, setEntityModal] = useState(false)
  const [relationModal, setRelationModal] = useState(false)
  const [editing, setEditing] = useState(null)
  const [form] = Form.useForm()
  const [relForm] = Form.useForm()

  useEffect(() => {
    api.get('/meta').then(setMeta).catch(() => {})
  }, [])

  const loadEntities = useCallback(async () => {
    setLoading(true)
    try {
      setEntities(await api.get(`/ontology/entities${qs({ type_code: typeFilter, keyword, page_size: 100 })}`))
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [typeFilter, keyword])

  const loadRelations = useCallback(async () => {
    try {
      setRelations(await api.get('/ontology/relations?page_size=100'))
    } catch (e) {
      message.error(e.message)
    }
  }, [])

  const loadAudits = useCallback(async () => {
    try {
      setAudits(await api.get('/ontology/audits?page_size=50'))
    } catch (e) {
      message.error(e.message)
    }
  }, [])

  useEffect(() => {
    api.get('/ontology/types').then(setTypes).catch(() => {})
  }, [])

  useEffect(() => {
    if (tab === 'entities') loadEntities()
    if (tab === 'relations') {
      loadRelations()
      if (!entities.items.length) loadEntities()
    }
    if (tab === 'audits') loadAudits()
  }, [tab, loadEntities, loadRelations, loadAudits])

  const saveEntity = async (values) => {
    try {
      if (editing) {
        await api.patch(`/ontology/entities/${editing.id}`, values)
        message.success('实体已更新')
      } else {
        await api.post('/ontology/entities', values)
        message.success('实体已新增')
      }
      setEntityModal(false)
      setEditing(null)
      form.resetFields()
      loadEntities()
      loadAudits()
    } catch (e) {
      message.error(e.message)
    }
  }

  const removeEntity = async (row) => {
    try {
      await api.del(`/ontology/entities/${row.id}`)
      message.success('实体已删除')
      loadEntities()
      loadAudits()
    } catch (e) {
      message.error(e.message)
    }
  }

  const saveRelation = async (values) => {
    try {
      await api.post('/ontology/relations', values)
      message.success('关系已新增')
      setRelationModal(false)
      relForm.resetFields()
      loadRelations()
      loadAudits()
    } catch (e) {
      message.error(e.message)
    }
  }

  const removeRelation = async (row) => {
    try {
      await api.del(`/ontology/relations/${row.id}`)
      message.success('关系已删除')
      loadRelations()
      loadAudits()
    } catch (e) {
      message.error(e.message)
    }
  }

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">本体管理</h2>
          <div className="page-sub">实体与关系的增删改全程审计；新问题类别在处理工单时自动发现登记</div>
        </div>
        <Button icon={<ReloadOutlined />} onClick={() => (tab === 'entities' ? loadEntities() : tab === 'relations' ? loadRelations() : loadAudits())}>
          刷新
        </Button>
      </div>

      <Row gutter={[14, 14]} style={{ marginBottom: 14 }}>
        {(types.entity_types || []).map((t) => (
          <Col xs={12} sm={8} lg={4} key={t.code}>
            <Card className="stat-card" bordered={false} bodyStyle={{ padding: '12px 14px' }}>
              <div className="stat-label">{t.name}</div>
              <div className="stat-value" style={{ fontSize: 22 }}>
                {t.count}
              </div>
              <div className="stat-foot" style={{ fontSize: 11 }}>
                {t.code}
              </div>
            </Card>
          </Col>
        ))}
      </Row>

      <Card className="soft-card" bordered={false} bodyStyle={{ paddingTop: 8 }}>
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: 'entities',
              label: '实体',
              children: (
                <>
                  <Space style={{ marginBottom: 12 }} wrap>
                    <Select
                      style={{ width: 190 }}
                      value={typeFilter}
                      onChange={setTypeFilter}
                      options={(meta?.entity_types || []).map((t) => ({ value: t.code, label: t.name }))}
                    />
                    <Input.Search
                      allowClear
                      placeholder="按名称 / code 搜索"
                      style={{ width: 240 }}
                      onSearch={setKeyword}
                    />
                    {canWrite && (
                      <Button
                        type="primary"
                        icon={<PlusOutlined />}
                        onClick={() => {
                          setEditing(null)
                          form.resetFields()
                          form.setFieldsValue({ type_code: typeFilter, status: 'active' })
                          setEntityModal(true)
                        }}
                      >
                        新增实体
                      </Button>
                    )}
                  </Space>
                  <Table
                    rowKey="id"
                    size="small"
                    loading={loading}
                    dataSource={entities.items}
                    pagination={{ pageSize: 12, showTotal: (n) => `共 ${n} 条` }}
                    columns={[
                      { title: 'code', dataIndex: 'code', width: 190 },
                      { title: '名称', dataIndex: 'name', width: 190 },
                      { title: '类型', dataIndex: 'type_label', width: 110 },
                      {
                        title: '状态',
                        dataIndex: 'status',
                        width: 90,
                        render: (v) => <Tag color={v === 'active' ? 'green' : 'default'}>{v}</Tag>,
                      },
                      {
                        title: '来源',
                        dataIndex: 'source',
                        width: 120,
                        render: (v) => (
                          <Tag color={v === 'static' ? 'blue' : v === 'auto_discovered' ? 'purple' : 'default'}>
                            {v}
                          </Tag>
                        ),
                      },
                      { title: '提及', dataIndex: 'mention_count', width: 70 },
                      {
                        title: '操作',
                        width: 130,
                        render: (_, row) =>
                          canWrite ? (
                            <Space size={4}>
                              <Button
                                type="link"
                                size="small"
                                icon={<EditOutlined />}
                                onClick={() => {
                                  setEditing(row)
                                  form.setFieldsValue({
                                    type_code: row.type_code,
                                    code: row.code,
                                    name: row.name,
                                    status: row.status,
                                  })
                                  setEntityModal(true)
                                }}
                              />
                              <Popconfirm
                                title="删除后关联关系一并移除"
                                disabled={row.source === 'static'}
                                onConfirm={() => removeEntity(row)}
                              >
                                <Button
                                  type="link"
                                  size="small"
                                  danger
                                  disabled={row.source === 'static'}
                                  icon={<DeleteOutlined />}
                                />
                              </Popconfirm>
                            </Space>
                          ) : (
                            <Text type="secondary">只读</Text>
                          ),
                      },
                    ]}
                  />
                </>
              ),
            },
            {
              key: 'relations',
              label: '关系',
              children: (
                <>
                  <Space style={{ marginBottom: 12 }}>
                    {canWrite && (
                      <Button
                        type="primary"
                        icon={<PlusOutlined />}
                        onClick={() => {
                          relForm.resetFields()
                          setRelationModal(true)
                        }}
                      >
                        新增关系
                      </Button>
                    )}
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      共 {relations.total} 条
                    </Text>
                  </Space>
                  <Table
                    rowKey="id"
                    size="small"
                    dataSource={relations.items}
                    pagination={{ pageSize: 12 }}
                    columns={[
                      { title: '关系', dataIndex: 'relation_label', width: 110 },
                      { title: '起点', dataIndex: 'from_name', width: 180 },
                      {
                        title: '终点',
                        dataIndex: 'to_name',
                        width: 180,
                        render: (v) => <Tag bordered={false}>{v}</Tag>,
                      },
                      { title: '权重', dataIndex: 'weight', width: 80 },
                      { title: '来源', dataIndex: 'source', width: 110 },
                      {
                        title: '操作',
                        width: 70,
                        render: (_, row) =>
                          canWrite ? (
                            <Popconfirm title="删除该关系？" onConfirm={() => removeRelation(row)}>
                              <Button type="link" danger size="small" icon={<DeleteOutlined />} />
                            </Popconfirm>
                          ) : null,
                      },
                    ]}
                  />
                </>
              ),
            },
            {
              key: 'types',
              label: '类型定义',
              children: (
                <Row gutter={[14, 14]}>
                  <Col xs={24} md={12}>
                    <Card type="inner" title="实体类型">
                      {(types.entity_types || []).map((t) => (
                        <div key={t.code} className="evidence-row" style={{ justifyContent: 'space-between' }}>
                          <span>
                            <Tag color="blue" bordered={false}>
                              {t.name}
                            </Tag>
                            {t.description}
                          </span>
                        </div>
                      ))}
                    </Card>
                  </Col>
                  <Col xs={24} md={12}>
                    <Card type="inner" title="关系类型">
                      {(types.relation_types || []).map((t) => (
                        <div key={t.code} className="evidence-row" style={{ justifyContent: 'space-between' }}>
                          <span>
                            <Tag color="purple" bordered={false}>
                              {t.name}
                            </Tag>
                            {t.description}
                          </span>
                          <Text type="secondary">{t.count}</Text>
                        </div>
                      ))}
                    </Card>
                  </Col>
                </Row>
              ),
            },
            {
              key: 'audits',
              label: '审计日志',
              children: (
                <Table
                  rowKey="id"
                  size="small"
                  dataSource={audits.items}
                  pagination={{ pageSize: 12 }}
                  columns={[
                    { title: '动作', dataIndex: 'action', width: 150 },
                    { title: '对象', dataIndex: 'target_kind', width: 90 },
                    { title: '摘要', dataIndex: 'summary' },
                    { title: '操作人', dataIndex: 'actor_name', width: 130 },
                    { title: '时间', dataIndex: 'created_at', width: 150, render: fmtTime },
                  ]}
                />
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title={editing ? '编辑实体' : '新增实体'}
        open={entityModal}
        onCancel={() => {
          setEntityModal(false)
          setEditing(null)
        }}
        onOk={() => form.submit()}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={saveEntity}>
          <Form.Item name="type_code" label="实体类型" rules={[{ required: true }]}>
            <Select options={(meta?.entity_types || []).map((t) => ({ value: t.code, label: t.name }))} disabled={!!editing} />
          </Form.Item>
          <Form.Item name="code" label="code（唯一，留空自动生成）">
            <Input placeholder="snake_case" disabled={!!editing} />
          </Form.Item>
          <Form.Item name="name" label="显示名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="status" label="状态">
            <Select
              options={[
                { value: 'active', label: '启用' },
                { value: 'inactive', label: '停用' },
              ]}
            />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="新增关系"
        open={relationModal}
        onCancel={() => setRelationModal(false)}
        onOk={() => relForm.submit()}
        destroyOnClose
      >
        <Form form={relForm} layout="vertical" onFinish={saveRelation} initialValues={{ weight: 1 }}>
          <Form.Item name="relation_code" label="关系类型" rules={[{ required: true }]}>
            <Select options={(meta?.relation_types || []).map((t) => ({ value: t.code, label: t.name }))} />
          </Form.Item>
          <Form.Item name="from_code" label="起点实体 code" rules={[{ required: true }]}>
            <Input placeholder="如 crash_on_launch" />
          </Form.Item>
          <Form.Item name="to_code" label="终点实体 code" rules={[{ required: true }]}>
            <Input placeholder="如 photo_search" />
          </Form.Item>
          <Form.Item name="weight" label="权重">
            <InputNumber min={0} max={5} step={0.1} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
