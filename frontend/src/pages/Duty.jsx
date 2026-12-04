import React, { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Button,
  Card,
  Col,
  DatePicker,
  Form,
  Input,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { DeleteOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import { api, fmtTime, qs } from '../api'

const { Text } = Typography

export default function Duty({ user }) {
  const canWrite = ['admin', 'content_ops'].includes(user?.role)
  const [rows, setRows] = useState([])
  const [users, setUsers] = useState([])
  const [teams, setTeams] = useState([])
  const [range, setRange] = useState([dayjs().subtract(1, 'day'), dayjs().add(7, 'day')])
  const [team, setTeam] = useState('')
  const [loading, setLoading] = useState(false)
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState(null)
  const [form] = Form.useForm()

  useEffect(() => {
    api
      .get('/users?page_size=100')
      .then((r) => setUsers(r.items || []))
      .catch(() => {})
    api
      .get('/routing/rules')
      .then((r) => setTeams([...new Set((r.items || []).map((x) => x.target_team))].filter(Boolean)))
      .catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get(
        `/duty/roster${qs({
          start: range?.[0]?.format('YYYY-MM-DD'),
          end: range?.[1]?.format('YYYY-MM-DD'),
          team,
          page_size: 200,
        })}`,
      )
      setRows(res.items || [])
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [range, team])

  useEffect(() => {
    load()
  }, [load])

  const userOptions = useMemo(
    () => users.map((u) => ({ value: u.id, label: `${u.display_name}（${u.role_label}）` })),
    [users],
  )

  const save = async (values) => {
    const payload = { ...values, duty_date: values.duty_date.format('YYYY-MM-DD') }
    try {
      if (editing) {
        await api.patch(`/duty/roster/${editing.id}`, payload)
        message.success('值班记录已更新')
      } else {
        await api.post('/duty/roster', payload)
        message.success('值班记录已新增')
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
      await api.del(`/duty/roster/${row.id}`)
      message.success('已删除')
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">值班管理</h2>
          <div className="page-sub">派单路由命中角色后，再按当天值班表落到具体的人；缺失时回退最近一天</div>
        </div>
        <Space wrap>
          <DatePicker.RangePicker
            value={range}
            onChange={(v) => setRange(v)}
            allowClear={false}
            style={{ width: 250 }}
          />
          <Select
            allowClear
            placeholder="团队"
            style={{ width: 150 }}
            value={team || undefined}
            onChange={(v) => setTeam(v || '')}
            options={teams.map((t) => ({ value: t, label: t }))}
          />
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
          {canWrite && (
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => {
                setEditing(null)
                form.resetFields()
                form.setFieldsValue({ duty_date: dayjs(), shift: 'day', status: 'on_duty' })
                setOpen(true)
              }}
            >
              排班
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
            { title: '日期', dataIndex: 'duty_date', width: 120 },
            {
              title: '团队',
              dataIndex: 'team',
              width: 160,
              render: (v) => <Tag color="geekblue">{v}</Tag>,
            },
            {
              title: '值班人',
              dataIndex: 'display_name',
              width: 160,
              render: (v, r) => (
                <Space size={6}>
                  <span>{v}</span>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {r.role_label}
                  </Text>
                </Space>
              ),
            },
            {
              title: '班次',
              dataIndex: 'shift',
              width: 90,
              render: (v) => <Tag bordered={false}>{v === 'day' ? '白班' : v === 'night' ? '夜班' : v}</Tag>,
            },
            {
              title: '状态',
              dataIndex: 'status',
              width: 100,
              render: (v) => (
                <Tag color={v === 'on_duty' ? 'green' : v === 'leave' ? 'orange' : 'default'}>
                  {v === 'on_duty' ? '在班' : v === 'leave' ? '请假' : v}
                </Tag>
              ),
            },
            { title: '备注', dataIndex: 'note' },
            {
              title: '操作',
              width: 150,
              render: (_, row) =>
                canWrite ? (
                  <Space size={2}>
                    <Button
                      type="link"
                      size="small"
                      onClick={() => {
                        setEditing(row)
                        form.setFieldsValue({
                          duty_date: dayjs(row.duty_date),
                          team: row.team,
                          user_id: row.user_id,
                          shift: row.shift,
                          status: row.status,
                          note: row.note,
                        })
                        setOpen(true)
                      }}
                    >
                      编辑
                    </Button>
                    <Popconfirm title="删除该值班记录？" onConfirm={() => remove(row)}>
                      <Button type="link" danger size="small" icon={<DeleteOutlined />} />
                    </Popconfirm>
                  </Space>
                ) : (
                  <Text type="secondary">只读</Text>
                ),
            },
          ]}
        />
      </Card>

      <Modal
        title={editing ? '编辑值班' : '新增排班'}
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
              <Form.Item name="duty_date" label="日期" rules={[{ required: true }]}>
                <DatePicker style={{ width: '100%' }} />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="team" label="团队" rules={[{ required: true }]}>
                <Select
                  options={teams.map((t) => ({ value: t, label: t }))}
                  showSearch
                  placeholder="如 内容运营组"
                />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="user_id" label="值班人" rules={[{ required: true }]}>
            <Select options={userOptions} showSearch optionFilterProp="label" />
          </Form.Item>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="shift" label="班次">
                <Select
                  options={[
                    { value: 'day', label: '白班' },
                    { value: 'night', label: '夜班' },
                  ]}
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="status" label="状态">
                <Select
                  options={[
                    { value: 'on_duty', label: '在班' },
                    { value: 'leave', label: '请假' },
                  ]}
                />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="note" label="备注">
            <Input.TextArea rows={2} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
