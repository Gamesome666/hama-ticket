import React, { useCallback, useEffect, useState } from 'react'
import {
  Button,
  Card,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { KeyOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import { api, fmtTime, qs } from '../api'

const { Text } = Typography

export default function Users({ user }) {
  const isAdmin = user?.role === 'admin'
  const [meta, setMeta] = useState(null)
  const [rows, setRows] = useState([])
  const [loading, setLoading] = useState(false)
  const [open, setOpen] = useState(false)
  const [resetOpen, setResetOpen] = useState(null)
  const [form] = Form.useForm()
  const [resetForm] = Form.useForm()
  const [keyword, setKeyword] = useState('')

  useEffect(() => {
    api.get('/meta').then(setMeta).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get(`/users${qs({ keyword, page_size: 100 })}`)
      setRows(res.items || [])
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [keyword])

  useEffect(() => {
    load()
  }, [load])

  const create = async (values) => {
    try {
      await api.post('/users', values)
      message.success('账号已创建')
      setOpen(false)
      form.resetFields()
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const patch = async (id, body) => {
    try {
      await api.patch(`/users/${id}`, body)
      message.success('已更新')
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const reset = async ({ password }) => {
    try {
      await api.post(`/users/${resetOpen.id}/reset-password`, { password })
      message.success('密码已重置')
      setResetOpen(null)
      resetForm.resetFields()
    } catch (e) {
      message.error(e.message)
    }
  }

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">用户管理</h2>
          <div className="page-sub">按角色区分权限：管理员全量、内容运营管本体与技能、客服/产研/运维按职能</div>
        </div>
        <Space>
          <Input.Search
            allowClear
            placeholder="账号 / 姓名"
            style={{ width: 200 }}
            onSearch={setKeyword}
          />
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          {isAdmin && (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setOpen(true)}>
              新建账号
            </Button>
          )}
        </Space>
      </div>

      <Card className="soft-card" bordered={false}>
        <Table
          rowKey="id"
          size="middle"
          loading={loading}
          dataSource={rows}
          pagination={{ pageSize: 12, showTotal: (n) => `共 ${n} 条` }}
          columns={[
            { title: '账号', dataIndex: 'username', width: 140 },
            { title: '姓名', dataIndex: 'display_name', width: 140 },
            {
              title: '角色',
              dataIndex: 'role_label',
              width: 120,
              render: (v, r) => <Tag color={r.role === 'admin' ? 'volcano' : 'blue'}>{v}</Tag>,
            },
            { title: '团队', dataIndex: 'team', width: 160 },
            {
              title: '状态',
              dataIndex: 'is_active',
              width: 110,
              render: (v, r) =>
                isAdmin ? (
                  <Switch size="small" checked={v} onChange={(c) => patch(r.id, { is_active: c })} />
                ) : (
                  <Tag color={v ? 'green' : 'default'}>{v ? '启用' : '停用'}</Tag>
                ),
            },
            { title: '最近登录', dataIndex: 'last_login_at', width: 150, render: fmtTime },
            {
              title: '操作',
              width: 130,
              render: (_, r) =>
                isAdmin ? (
                  <Button type="link" size="small" icon={<KeyOutlined />} onClick={() => setResetOpen(r)}>
                    重置密码
                  </Button>
                ) : (
                  <Text type="secondary">只读</Text>
                ),
            },
          ]}
        />
      </Card>

      <Modal
        title="新建账号"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={create} initialValues={{ role: 'customer_service' }}>
          <Form.Item name="username" label="账号" rules={[{ required: true }]}>
            <Input autoComplete="off" />
          </Form.Item>
          <Form.Item name="display_name" label="姓名" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="password" label="初始密码" rules={[{ required: true, min: 6 }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item name="role" label="角色" rules={[{ required: true }]}>
            <Select options={(meta?.roles || []).map((r) => ({ value: r.value, label: r.label }))} />
          </Form.Item>
          <Form.Item name="team" label="团队">
            <Input placeholder="如 内容运营组" />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`重置密码 · ${resetOpen?.display_name || ''}`}
        open={!!resetOpen}
        onCancel={() => setResetOpen(null)}
        onOk={() => resetForm.submit()}
        destroyOnClose
      >
        <Form form={resetForm} layout="vertical" onFinish={reset}>
          <Form.Item name="password" label="新密码" rules={[{ required: true, min: 6 }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
