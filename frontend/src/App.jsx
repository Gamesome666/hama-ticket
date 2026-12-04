import React, { useEffect, useMemo, useState } from 'react'
import { Layout, Menu, Avatar, Dropdown, Tag, Space, Spin, Button } from 'antd'
import {
  AppstoreOutlined,
  DashboardOutlined,
  DeploymentUnitOutlined,
  FileTextOutlined,
  LogoutOutlined,
  NodeIndexOutlined,
  ReadOutlined,
  ScheduleOutlined,
  SettingOutlined,
  ThunderboltOutlined,
  UserOutlined,
  TeamOutlined,
} from '@ant-design/icons'
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { api, clearSession, currentUser, getToken, ROLE_LABELS } from './api'
import Login from './pages/Login'
import Dashboard from './pages/Dashboard'
import Tickets from './pages/Tickets'
import TicketDetail from './pages/TicketDetail'
import Graph from './pages/Graph'
import Ontology from './pages/Ontology'
import Skills from './pages/Skills'
import Duty from './pages/Duty'
import Routing from './pages/Routing'
import Knowledge from './pages/Knowledge'
import Users from './pages/Users'

const { Header, Sider, Content } = Layout

const MENU = [
  { key: '/dashboard', icon: <DashboardOutlined />, label: '处理总览' },
  { key: '/tickets', icon: <AppstoreOutlined />, label: '工单中心' },
  { key: '/knowledge', icon: <ReadOutlined />, label: '知识库' },
  { key: '/graph', icon: <NodeIndexOutlined />, label: '知识图谱' },
  { key: '/ontology', icon: <DeploymentUnitOutlined />, label: '本体管理' },
  { key: '/skills', icon: <ThunderboltOutlined />, label: '技能管理' },
  { key: '/duty', icon: <ScheduleOutlined />, label: '值班管理' },
  { key: '/routing', icon: <SettingOutlined />, label: '派单规则' },
  { key: '/users', icon: <TeamOutlined />, label: '用户管理', adminOnly: true },
]

export default function App() {
  const [user, setUser] = useState(currentUser())
  const [booting, setBooting] = useState(Boolean(getToken()))
  const navigate = useNavigate()
  const location = useLocation()

  useEffect(() => {
    if (!getToken()) {
      setBooting(false)
      return
    }
    api
      .get('/auth/me')
      .then((me) => setUser(me))
      .catch(() => {
        clearSession()
        setUser({})
      })
      .finally(() => setBooting(false))
  }, [])

  const loggedIn = Boolean(getToken() && user && user.username)

  const menuItems = useMemo(
    () =>
      MENU.filter((m) => !m.adminOnly || user.role === 'admin').map((m) => ({
        key: m.key,
        icon: m.icon,
        label: m.label,
      })),
    [user.role],
  )

  if (booting) {
    return (
      <div className="boot-screen">
        <Spin size="large" tip="正在加载会话…">
          <div style={{ padding: 40 }} />
        </Spin>
      </div>
    )
  }

  if (!loggedIn) {
    return (
      <Routes>
        <Route path="/login" element={<Login onLogin={(u) => setUser(u)} />} />
        <Route path="*" element={<Navigate to="/login" replace />} />
      </Routes>
    )
  }

  const selected = MENU.map((m) => m.key).find((k) => location.pathname.startsWith(k)) || '/dashboard'

  return (
    <Layout className="app-shell">
      <Sider width={216} className="app-sider" theme="dark">
        <div className="brand">
          <div className="brand-mark">
            <ThunderboltOutlined />
          </div>
          <div>
            <div className="brand-title">蛤蟆工单</div>
            <div className="brand-sub">Hama Ticket · Agent Harness</div>
          </div>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[selected]}
          items={menuItems}
          onClick={({ key }) => navigate(key)}
          className="app-menu"
        />
        <div className="sider-foot">
          <div className="dot" />
          <span>Kafka · Milvus · Neo4j</span>
        </div>
      </Sider>
      <Layout>
        <Header className="app-header">
          <div className="header-title">
            {MENU.find((m) => m.key === selected)?.label || '工单中心'}
            <span className="header-tip">内循环：有变更 → 异步分析 → 结果回传</span>
          </div>
          <Space size={14}>
            <Tag color="processing" bordered={false}>
              {ROLE_LABELS[user.role] || user.role}
            </Tag>
            <Dropdown
              menu={{
                items: [
                  {
                    key: 'logout',
                    icon: <LogoutOutlined />,
                    label: '退出登录',
                    onClick: () => {
                      clearSession()
                      setUser({})
                      navigate('/login')
                    },
                  },
                ],
              }}
            >
              <Space className="user-chip">
                <Avatar size={28} icon={<UserOutlined />} style={{ background: '#2f54eb' }} />
                <span>{user.display_name || user.username}</span>
              </Space>
            </Dropdown>
          </Space>
        </Header>
        <Content className="app-content">
          <Routes>
            <Route path="/login" element={<Navigate to="/dashboard" replace />} />
            <Route path="/dashboard" element={<Dashboard />} />
            <Route path="/tickets" element={<Tickets />} />
            <Route path="/tickets/:ticketNo" element={<TicketDetail />} />
            <Route path="/knowledge" element={<Knowledge user={user} />} />
            <Route path="/graph" element={<Graph />} />
            <Route path="/ontology" element={<Ontology user={user} />} />
            <Route path="/skills" element={<Skills user={user} />} />
            <Route path="/duty" element={<Duty user={user} />} />
            <Route path="/routing" element={<Routing user={user} />} />
            <Route path="/users" element={<Users user={user} />} />
            <Route path="*" element={<Navigate to="/dashboard" replace />} />
          </Routes>
        </Content>
      </Layout>
    </Layout>
  )
}
