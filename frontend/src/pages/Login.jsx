import React, { useState } from 'react'
import { Alert, Button, Form, Input, Typography } from 'antd'
import { LockOutlined, ThunderboltOutlined, UserOutlined } from '@ant-design/icons'
import { api, setSession } from '../api'

const DEMO = [
  ['admin', 'admin123', '管理员'],
  ['co01', 'co123456', '内容运营'],
  ['cs01', 'cs123456', '客服'],
  ['dev01', 'dev123456', '产研'],
]

export default function Login({ onLogin }) {
  const [form] = Form.useForm()
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async (values) => {
    setLoading(true)
    setError('')
    try {
      const res = await api.post('/auth/login', values)
      setSession(res.access_token, res.user)
      onLogin(res.user)
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="login-wrap">
      <div className="login-hero">
        <div className="brand" style={{ padding: 0 }}>
          <div className="brand-mark">
            <ThunderboltOutlined />
          </div>
          <div>
            <div className="brand-title">蛤蟆工单</div>
            <div className="brand-sub">Hama Ticket · Agent Harness</div>
          </div>
        </div>
        <h1>
          工单进来，
          <br />
          AI 已经在处理了。
        </h1>
        <p>
          五个 Agent 通过消息总线接力：分类 → 提取 → 三路检索推荐 → 话术 → 回流写卡片。
          客服刷新详情页即可看到结论，一键采纳自动按角色映射路由到当班同学。
        </p>
        <div className="login-chips">
          <span>LangGraph 状态机</span>
          <span>RAG 三路加权</span>
          <span>GraphRAG 本体</span>
          <span>Skill 热更新</span>
          <span>数据飞轮</span>
        </div>
      </div>
      <div className="login-panel">
        <div className="login-form">
          <Typography.Title level={3} style={{ marginBottom: 4 }}>
            登录控制台
          </Typography.Title>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 20 }}>
            使用内部账号登录，权限按角色区分。
          </Typography.Paragraph>
          {error && <Alert type="error" message={error} showIcon style={{ marginBottom: 14 }} />}
          <Form form={form} layout="vertical" onFinish={submit} initialValues={{ username: 'admin', password: 'admin123' }}>
            <Form.Item name="username" label="账号" rules={[{ required: true, message: '请输入账号' }]}>
              <Input prefix={<UserOutlined />} placeholder="admin" size="large" autoComplete="username" />
            </Form.Item>
            <Form.Item name="password" label="密码" rules={[{ required: true, message: '请输入密码' }]}>
              <Input.Password prefix={<LockOutlined />} placeholder="••••••" size="large" autoComplete="current-password" />
            </Form.Item>
            <Button type="primary" htmlType="submit" size="large" block loading={loading}>
              进入控制台
            </Button>
          </Form>
          <div className="demo-accounts">
            <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 6 }}>演示账号（点击填充）</div>
            {DEMO.map(([u, p, label]) => (
              <div
                key={u}
                className="row"
                onClick={() => form.setFieldsValue({ username: u, password: p })}
              >
                <span>
                  {u} · {label}
                </span>
                <span>{p}</span>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  )
}
