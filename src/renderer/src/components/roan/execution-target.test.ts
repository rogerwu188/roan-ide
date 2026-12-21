import { strict as assert } from 'node:assert'
import { it } from 'vitest'
import { ChatDraft } from './project-chat'
import {
  handoff, initialMode, poolInfo, rememberMode, validDestination, type CheckedTarget
} from './execution-target'

const scope = { expectedOwner: 'server-user-digest', project: 'alpha' }
const ssh: CheckedTarget = {
  mode: 'ssh', hostId: 'runtime:remote', host: 'remote', workspace: 'repo::/src',
  path: '/src', generation: '1', agent: 'codex', model: 'test-model'
}
const local: CheckedTarget = { ...ssh, host: '本地电脑', mode: 'local', hostId: 'local' }

it('stores only a mode per server/account digest and project, with pool history precedence', () => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'window')
  const saved = new Map<string, string>()
  const localStorage = {
    setItem: (k: string, v: string) => saved.set(k, v),
    getItem: (k: string) => saved.get(k)
  }
  Object.defineProperty(globalThis, 'window', { configurable: true, value: { localStorage } })
  try {
    assert.equal(initialMode(scope, null), 'pool')
    rememberMode(scope, 'ssh')
    assert.equal(initialMode(scope, null), 'ssh')
    assert.equal(initialMode(scope, 'old-task'), 'pool')
    assert.equal(initialMode({ ...scope, expectedOwner: 'another-digest' }, null), 'pool')
    assert.equal(initialMode({ ...scope, project: 'beta' }, null), 'pool')
    assert.deepEqual([...saved.values()], ['ssh'])
    assert.ok(!JSON.stringify([...saved]).includes(ssh.path))
    localStorage.getItem = () => { throw new Error('disabled') }
    assert.equal(initialMode(scope, null), 'pool')
  } finally {
    if (descriptor) Object.defineProperty(globalThis, 'window', descriptor)
    else Reflect.deleteProperty(globalThis, 'window')
  }
})

it('displays reported pool values without guessing a model', () => {
  assert.match(poolInfo(), /模型未上报/)
  assert.match(poolInfo({
    id: 'task', status: 'running', worker_label: 'worker', adapter: 'codex',
    exec_model: { models: ['test-model'] }
  }), /worker.*codex.*test-model/)
})

it('rejects direct relays, missing paths and wrong owners before activation', async () => {
  assert.equal(validDestination({ ...ssh, hostId: 'ssh:relay' }), false)
  assert.equal(validDestination({ ...local, path: ' ' }), false)
  assert.equal(validDestination({ ...local, hostId: ssh.hostId }), false)
  for (const change of [
    null, { hostId: 'runtime:other' as const }, { workspace: 'other' }, { folderId: 'other' },
    { generation: '2' }, { path: '/other' }, { agent: 'claude' as const }, { model: 'other' }
  ]) {
    let activated = false
    const result = await handoff(ssh, {
      current: () => true, matches: () => true,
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
        start: async guard => {
          creating = true
          if (!guard()) return 'failed'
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
  const send = () => native.openNative(async prompt => {
    calls++
    assert.equal(prompt, '原生消息')
    return handoff(ssh, {
      current: () => true, matches: () => true, check: async () => ssh,
      activate: () => true,
      start: async guard => {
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
