import { strict as assert } from 'node:assert'
import { beforeAll, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import { taskInsight } from './roan-pool-view'
import { ChatDraft } from './project-chat'
import { handoff, poolInfo, validDestination, type CheckedTarget } from './execution-target'

beforeAll(() => setRendererUiLanguage('zh'))

it('shows quota holds on queued tasks and pending media, clearing them once the hold ends', () => {
  const task = { id: 'sample', status: 'queued', waiting_reason: 'member_quota' }
  assert.equal(poolInfo(task), '等待额度')
  assert.equal(
    poolInfo({ ...task, status: 'running', wait_reason_text: '正在等待额度' }),
    '正在等待额度'
  )
  assert.equal(poolInfo({ ...task, waiting_reason: undefined }), '排队中')
  assert.equal(poolInfo({ ...task, status: 'succeeded' }), '')
})

const scope = { expectedOwner: 'server-user-digest', project: 'alpha' }
const ssh: CheckedTarget = {
  mode: 'ssh',
  hostId: 'runtime:remote',
  host: 'remote',
  workspace: 'repo::/src',
  path: '/src',
  generation: '1',
  agent: 'codex',
  model: 'test-model'
}
const local: CheckedTarget = { ...ssh, host: '本地电脑', mode: 'local', hostId: 'local' }

const run = { id: 'task', kind: 'run', status: 'running', worker_label: 'worker', adapter: 'codex' }
const stamp = { at: '2026-12-20T12:00:00.000000Z', executor_lease: 17 }
const launch = { ...stamp, source: 'worker.launch', model: 'alias', reasoning_effort: 'ultra' }
const fact = { ...stamp, source: 'turn.completed', model: 'relay/real', reasoning_effort: 'low' }
const evidence = {
  adapter: 'codex',
  current: 0,
  confirmation: 'reported',
  effort_state: 'reported',
  requested: [launch, { ...launch, source: 'turn.started', model: 'intent' }],
  reported: [fact]
}

it('shows the scheduler stage until launch and omits missing model information after completion', () => {
  assert.equal(poolInfo(), '等待发送')
  assert.equal(poolInfo({ id: 'new', status: 'queued' }), '排队中')
  assert.equal(
    poolInfo({ ...run, status: 'queued', exec_model: evidence }),
    'worker · Codex · 排队中'
  )
  for (const stage of ['备料中：创建工作副本', '创建工作副本', '正在准备（创建工作副本）']) {
    assert.equal(
      poolInfo({ ...run, worker_label: '74#机', status: 'leased', stage, exec_model: evidence }),
      '74#机 · Codex · 正在准备（创建工作副本）'
    )
  }
  assert.equal(poolInfo({ ...run, status: 'leased' }), 'worker · Codex · 正在准备')
  for (const stage of ['push', 'upload'] as const) {
    assert.equal(poolInfo({ ...run, finishing: { stage } }), 'worker · Codex')
  }
  for (const exec_model of [
    null,
    { state: 'reported', models: ['legacy'] },
    { configured: [fact], attempts: [evidence], reasoning_effort: 'high' },
    { ...evidence, current: null },
    { ...evidence, current: -1 },
    { ...evidence, state: 'pending' },
    { ...evidence, adapter: 'gemini' },
    { requested: {}, reported: [fact, null] }
  ]) {
    assert.equal(poolInfo({ ...run, exec_model }), 'worker · Codex · 执行中')
  }
  for (const status of ['succeeded', 'failed', 'cancelled', 'stopped']) {
    assert.equal(poolInfo({ ...run, status }), 'worker · Codex')
    assert.equal(
      poolInfo({ ...run, status, exec_model: evidence }),
      'worker · Codex · 请求 alias · ultra · 实际 relay/real · low'
    )
  }
})

it('shows a single model at launch and when confirmed, and separates conflicting reports', () => {
  const task = { ...run, worker_label: '74#机' }
  const request = { ...launch, model: 'gpt-6.3-astra' }
  const report = { ...request, source: 'turn.completed' }
  for (const reported of [[], [report]]) {
    assert.equal(
      poolInfo({ ...task, exec_model: { ...evidence, requested: [request], reported } }),
      '74#机 · Codex · gpt-6.3-astra · ultra'
    )
  }
  for (const source of [
    'turn.completed',
    'turn.completed.response',
    'response.completed.response'
  ]) {
    const different = { ...run, exec_model: { ...evidence, reported: [{ ...fact, source }] } }
    assert.equal(poolInfo(different), 'worker · Codex · 请求 alias · ultra · 实际 relay/real · low')
    const rows = taskInsight(different)
    assert.equal(rows.find((r) => r.key === 'requested')?.value, 'alias · 请求推理强度 ultra')
    assert.equal(rows.find((r) => r.key === 'actual')?.value, 'relay/real · 实际推理强度 low')
  }
  assert.equal(
    poolInfo({ ...run, exec_model: { ...evidence, reported: [{ ...fact, model: 'alias' }] } }),
    'worker · Codex · 请求 alias · ultra · 实际 alias · low'
  )
})

it('never joins separate observations, including a newer effort-only report', () => {
  const partial = { ...fact, reasoning_effort: undefined }
  const effort = { ...fact, model: undefined }
  const first = poolInfo({
    ...run,
    exec_model: {
      ...evidence,
      requested: [{ ...launch, model: undefined }, evidence.requested[1]],
      reported: [fact, effort, partial],
      reasoning_effort: 'high',
      effort_state: 'unreported'
    }
  })
  assert.equal(first, 'worker · Codex · relay/real')
  const second = poolInfo({
    ...run,
    exec_model: {
      ...evidence,
      requested: [evidence.requested[1]],
      reported: [partial, effort],
      confirmation: 'unreported'
    }
  })
  assert.equal(second, 'worker · Codex · 请求 intent · ultra（轮次意向） · 实际 推理强度 low')
  const info = poolInfo({
    ...run,
    exec_model: {
      ...evidence,
      requested: [],
      reported: [{ ...fact, reasoning_effort: 'unknown' }]
    }
  })
  assert.equal(info, 'worker · Codex · relay/real')
  for (const adapter of ['claude_code', 'gemini']) {
    const record = poolInfo({
      ...run,
      adapter,
      exec_model: {
        adapter,
        state: 'reported',
        current: 0,
        models: ['init-name']
      }
    })
    assert.match(record, /^worker · (Claude|Gemini) · init-name$/)
  }
})

it('rejects unconfirmed, malformed and cross-lease completions without scanning back', () => {
  for (const patch of [
    { confirmation: 'unreported' },
    { confirmation: undefined },
    { reported: [] },
    ...[
      { source: 'turn.started' },
      { source: 'worker.launch' },
      { at: '' },
      { executor_lease: 16 },
      { model: 'bad name' },
      { model: 7 },
      { executor_lease: null }
    ].map((extra) => ({
      reported: [fact, { ...fact, ...extra }]
    }))
  ]) {
    const task = { ...run, exec_model: { ...evidence, ...patch } }
    assert.equal(poolInfo(task), 'worker · Codex · alias · ultra')
    assert.equal(
      taskInsight(task).find((r) => r.key === 'actual'),
      undefined
    )
  }
})

it('rejects direct relays, missing paths and wrong owners before activation', async () => {
  assert.equal(validDestination({ ...ssh, hostId: 'ssh:relay' }), false)
  assert.equal(validDestination({ ...local, path: ' ' }), false)
  assert.equal(validDestination({ ...local, hostId: ssh.hostId }), false)
  for (const change of [
    null,
    { hostId: 'runtime:other' as const },
    { workspace: 'other' },
    { folderId: 'other' },
    { generation: '2' },
    { path: '/other' },
    { agent: 'claude' as const },
    { model: 'other' }
  ]) {
    let activated = false
    const result = await handoff(ssh, {
      current: () => true,
      matches: () => true,
      check: async () => change && { ...ssh, ...change },
      activate: () => (activated = true),
      start: async () => 'sent'
    })
    assert.equal(result, 'failed')
    assert.equal(activated, false)
  }
})

it('checks the active project and connection again immediately before native creation', async () => {
  for (const target of [local, ssh]) {
    for (const stale of ['account/project', 'connection', 'neither']) {
      let creating = false
      let calls = 0
      const outcome = await handoff(target, {
        current: () => !creating || stale !== 'account/project',
        matches: () => !creating || stale !== 'connection',
        check: async () => target,
        activate: () => true,
        start: async (guard) => {
          creating = true
          if (!guard()) {
            return 'failed'
          }
          calls++
          assert.equal(guard(), false)
          return 'sent'
        }
      })
      assert.equal(calls, stale === 'neither' ? 1 : 0)
      assert.equal(outcome, calls ? 'sent' : 'failed')
    }
  }
})

it('holds uncertain sends for manual review and preserves other modes during draft handoff', async () => {
  const pool = new ChatDraft(scope, 'old-task')
  const native = new ChatDraft(scope, null)
  pool.edit('池追问')
  native.edit('原生消息')
  let calls = 0
  const send = () =>
    native.openNative(async (prompt) => {
      calls++
      assert.equal(prompt, '原生消息')
      return handoff(ssh, {
        current: () => true,
        matches: () => true,
        check: async () => ssh,
        activate: () => true,
        start: async (guard) => {
          guard()
          throw new Error('lost reply')
        }
      })
    })
  assert.deepEqual(await Promise.all([send(), send()]), [false, false])
  assert.equal(await send(), false)
  assert.equal(calls, 1)
  assert.ok(native.snapshot().uncertain)
  native.allowNativeRetry()
  assert.equal(await native.openNative(async () => 'failed'), false)
  assert.equal(native.snapshot().text, '原生消息')
  assert.equal(await native.openNative(async () => 'draft'), true)
  assert.equal(native.snapshot().text, '')
  assert.equal(pool.snapshot().text, '池追问')
})
