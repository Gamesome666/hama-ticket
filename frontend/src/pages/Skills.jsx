import React, { useCallback, useEffect, useState } from 'react'
import {
  Button,
  Card,
  Col,
  Drawer,
  Form,
  Input,
  Modal,
  Row,
  Select,
  Space,
  Tag,
  Timeline,
  Typography,
  message,
} from 'antd'
import { CloudUploadOutlined, HistoryOutlined, PlusOutlined, ThunderboltOutlined } from '@ant-design/icons'
import { api, fmtTime, qs } from '../api'

const { Text, Paragraph } = Typography

const STAGE_LABELS = {
  extract: '内容提取',
  recommend: '方案推荐',
  talktrack: '分类话术',
  routing: '派单路由',
  closure: '关单判定',
}

export default function Skills({ user }) {
  const canWrite = ['admin', 'content_ops'].includes(user?.role)
  const [meta, setMeta] = useState(null)
  const [rows, setRows] = useState([])
  const [stages, setStages] = useState([])
  const [stage, setStage] = useState('')
  const [loading, setLoading] = useState(false)
  const [drawer, setDrawer] = useState(null)
  const [draft, setDraft] = useState('')
  const [descDraft, setDescDraft] = useState('')
  const [createOpen, setCreateOpen] = useState(false)
  const [publishOpen, setPublishOpen] = useState(false)
  const [rollbackOpen, setRollbackOpen] = useState(false)
  const [changelog, setChangelog] = useState('')
  const [rollbackVersion, setRollbackVersion] = useState(null)
  const [form] = Form.useForm()

  useEffect(() => {
    api.get('/meta').then(setMeta).catch(() => {})
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await api.get(`/skills${qs({ stage, page_size: 100 })}`)
      setRows(res.items || [])
      setStages(res.stages || [])
    } catch (e) {
      message.error(e.message)
    } finally {
      setLoading(false)
    }
  }, [stage])

  useEffect(() => {
    load()
  }, [load])

  const open = async (slug) => {
    try {
      const res = await api.get(`/skills/${slug}`)
      setDrawer(res)
      setDraft(res.skill.body_md || '')
      setDescDraft(res.skill.description || '')
    } catch (e) {
      message.error(e.message)
    }
  }

  const saveDraft = async () => {
    try {
      const res = await api.patch(`/skills/${drawer.skill.slug}`, {
        body_md: draft,
        description: descDraft,
      })
      setDrawer({ ...drawer, skill: { ...res.skill } })
      message.success('已保存为草稿，发布后下一单生效')
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const publish = async () => {
    try {
      const res = await api.post(`/skills/${drawer.skill.slug}/publish`, { changelog })
      setDrawer((d) => ({ ...d, skill: res.skill }))
      setPublishOpen(false)
      setChangelog('')
      message.success(`已发布 v${res.skill.version}，技能热更新完成`)
      open(res.skill.slug)
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const rollback = async () => {
    try {
      await api.post(`/skills/${drawer.skill.slug}/rollback`, {
        version: rollbackVersion,
        changelog: changelog || `回滚自 v${rollbackVersion}`,
      })
      setRollbackOpen(false)
      message.success('已回滚并发布新版本')
      open(drawer.skill.slug)
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const create = async (values) => {
    try {
      await api.post('/skills', values)
      setCreateOpen(false)
      form.resetFields()
      message.success('技能已创建')
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const archive = async (slug) => {
    try {
      await api.del(`/skills/${slug}`)
      message.success('已下线')
      setDrawer(null)
      load()
    } catch (e) {
      message.error(e.message)
    }
  }

  const grouped = (stage ? stages.filter((s) => s.code === stage) : stages).map((s) => ({
    ...s,
    items: rows.filter((r) => r.stage === s.code),
  }))

  return (
    <div>
      <div className="page-head">
        <div>
          <h2 className="page-title">技能管理</h2>
          <div className="page-sub">
            经验沉淀成 SKILL.md，渐进加载；编辑 → 发布 → 下一单生效，客服仅可查看
          </div>
        </div>
        <Space>
          <Select
            allowClear
            style={{ width: 160 }}
            placeholder="按挂载环节筛选"
            value={stage || undefined}
            onChange={(v) => setStage(v || '')}
            options={(meta?.skill_stages || Object.entries(STAGE_LABELS).map(([value, label]) => ({ value, label })))}
          />
          {canWrite && (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
              新建技能
            </Button>
          )}
        </Space>
      </div>

      {grouped.map((group) => (
        <Card
          key={group.code}
          className="soft-card"
          bordered={false}
          style={{ marginBottom: 14 }}
          title={
            <Space>
              <ThunderboltOutlined style={{ color: '#2f54eb' }} />
              <span>{group.label}</span>
              <Tag bordered={false}>{group.items.length}</Tag>
            </Space>
          }
          loading={loading}
        >
          <Row gutter={[12, 12]}>
            {group.items.map((s) => (
              <Col xs={24} md={12} xl={8} key={s.slug}>
                <Card
                  size="small"
                  hoverable
                  onClick={() => open(s.slug)}
                  style={{ borderRadius: 12, borderColor: '#e6eaf3' }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                    <div style={{ fontWeight: 650 }}>{s.name}</div>
                    <Tag color={s.status === 'published' ? 'green' : s.status === 'draft' ? 'gold' : 'default'}>
                      v{s.version} · {s.status_label}
                    </Tag>
                  </div>
                  <Paragraph type="secondary" ellipsis={{ rows: 2 }} style={{ margin: '6px 0 0', fontSize: 12.5 }}>
                    {s.description || '（无摘要）'}
                  </Paragraph>
                  <Text type="secondary" style={{ fontSize: 11.5 }}>
                    {s.slug} · 更新 {fmtTime(s.updated_at)}
                  </Text>
                </Card>
              </Col>
            ))}
            {!group.items.length && <Col span={24}><Text type="secondary">该环节暂无技能</Text></Col>}
          </Row>
        </Card>
      ))}

      <Drawer
        width={620}
        open={!!drawer}
        onClose={() => setDrawer(null)}
        title={drawer ? `${drawer.skill.name} · v${drawer.skill.version}` : ''}
        extra={
          canWrite &&
          drawer && (
            <Space>
              <Button onClick={saveDraft}>保存草稿</Button>
              <Button
                type="primary"
                icon={<CloudUploadOutlined />}
                onClick={() => {
                  setChangelog('')
                  setPublishOpen(true)
                }}
              >
                发布
              </Button>
            </Space>
          )
        }
      >
        {drawer && (
          <>
            <Space size={8} wrap style={{ marginBottom: 10 }}>
              <Tag color="blue" bordered={false}>
                {STAGE_LABELS[drawer.skill.stage]}
              </Tag>
              <Tag color={drawer.skill.status === 'published' ? 'green' : 'gold'}>{drawer.skill.status_label}</Tag>
              <Text type="secondary" style={{ fontSize: 12 }}>
                发布时长 {fmtTime(drawer.skill.published_at)}
              </Text>
            </Space>
            <Text type="secondary" style={{ fontSize: 12 }}>
              说明（一句话摘要，Harness 先看这个决定要不要加载正文）
            </Text>
            <Input
              value={descDraft}
              onChange={(e) => setDescDraft(e.target.value)}
              disabled={!canWrite}
              style={{ margin: '6px 0 14px' }}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              SKILL.md 正文
            </Text>
            <Input.TextArea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              readOnly={!canWrite}
              autoSize={{ minRows: 12, maxRows: 20 }}
              style={{ marginTop: 6, fontFamily: 'Consolas, monospace', fontSize: 13 }}
            />

            <div className="ai-block-title">版本历史</div>
            <Timeline
              items={(drawer.versions || []).map((v) => ({
                color: v.version === drawer.skill.version ? 'blue' : 'gray',
                children: (
                  <div>
                    <Space size={8}>
                      <Tag bordered={false}>v{v.version}</Tag>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {fmtTime(v.created_at)} · {v.changelog}
                      </Text>
                      {canWrite && v.version !== drawer.skill.version && (
                        <Button
                          type="link"
                          size="small"
                          icon={<HistoryOutlined />}
                          onClick={() => {
                            setRollbackVersion(v.version)
                            setRollbackOpen(true)
                          }}
                        >
                          回滚到此版本
                        </Button>
                      )}
                    </Space>
                  </div>
                ),
              }))}
            />
            {canWrite && (
              <Button danger block onClick={() => archive(drawer.skill.slug)}>
                下线该技能
              </Button>
            )}
          </>
        )}
      </Drawer>

      <Modal
        title="发布技能"
        open={publishOpen}
        onCancel={() => setPublishOpen(false)}
        onOk={publish}
        okText="发布并热更新"
        destroyOnClose
      >
        <Paragraph type="secondary">
          发布后立即失效缓存，下一张工单起生效；正在处理的工单不受影响。
        </Paragraph>
        <Input.TextArea
          rows={3}
          value={changelog}
          onChange={(e) => setChangelog(e.target.value)}
          placeholder="变更说明（可选）"
        />
      </Modal>

      <Modal
        title={`回滚到 v${rollbackVersion}`}
        open={rollbackOpen}
        onCancel={() => setRollbackOpen(false)}
        onOk={rollback}
        okText="确认回滚"
        destroyOnClose
      >
        <Paragraph type="secondary">回滚会以旧正文生成一个新版本号，保证审计可追溯。</Paragraph>
        <Input.TextArea
          rows={2}
          value={changelog}
          onChange={(e) => setChangelog(e.target.value)}
          placeholder="回滚原因（可选）"
        />
      </Modal>

      <Modal
        title="新建技能"
        open={createOpen}
        onCancel={() => setCreateOpen(false)}
        onOk={() => form.submit()}
        destroyOnClose
        width={560}
      >
        <Form form={form} layout="vertical" onFinish={create} initialValues={{ stage: 'recommend', publish: true }}>
          <Row gutter={12}>
            <Col span={12}>
              <Form.Item name="slug" label="slug" rules={[{ required: true, message: '请输入 slug' }]}>
                <Input placeholder="如 refund-tone" />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="stage" label="挂载环节" rules={[{ required: true }]}>
                <Select options={Object.entries(STAGE_LABELS).map(([value, label]) => ({ value, label }))} />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="name" label="名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="description" label="一句话摘要">
            <Input placeholder="Harness 依据摘要决定是否加载正文" />
          </Form.Item>
          <Form.Item name="body_md" label="SKILL.md">
            <Input.TextArea rows={6} style={{ fontFamily: 'Consolas, monospace' }} />
          </Form.Item>
          <Form.Item name="publish" label="立即发布" valuePropName="checked">
            <Select
              options={[
                { value: true, label: '是（下一单生效）' },
                { value: false, label: '否（存为草稿）' },
              ]}
            />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
