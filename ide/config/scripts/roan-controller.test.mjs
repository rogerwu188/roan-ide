import { strict as assert } from 'node:assert'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { test, vi } from 'vitest'
import { ControllerMcp } from '../../src/main/roan/controller/mcp.ts'
import { ControllerSession } from '../../src/main/roan/controller/session.ts'

const token = 'fake-private-credential'
const sid = 'test-mcp-connection'
const pending = { task_id: 't_done', state: 'pending', commit_sha: 'd34db33f' }
const another = {
  member: { name: 'Example member' },
  session_id: 'other',
  model: 'Claude',
  last_seen_at: new Date().toISOString(),
  deadline: new Date(Date.now() + 2700000).toISOString()
}

async function fixture(t) {
  const f = {
    calls: [],
    prompts: [],
    replies: [],
    failures: [],
    brief: {
      version: 10,
      goal: 'Demo',
      awaiting_user: '',
      next_check: '',
      in_progress: [{ task_id: 't_before', note: 'check', status: 'failed' }],
      last_handover: { note: 'Previously' }
    },
    seat: { enabled: true, state: 'vacant', sequence: 6, controller: null, timeout_minutes: 45 }
  }
  const server = createServer(async (req, res) => {
    const parts = []
    for await (const chunk of req) {
      parts.push(chunk)
    }
    const { id, method, params } = JSON.parse(Buffer.concat(parts).toString())
    const send = (result) => res.end(JSON.stringify({ jsonrpc: '2.0', id, result }))
    const error = (code, current) =>
      send({
        isError: true,
        content: [{ type: 'text', text: `409 ${JSON.stringify({ error_code: code, current })}` }]
      })
    const ok = (structuredContent) => send({ structuredContent })
    if (req.headers.authorization !== `Bearer ${token}`) {
      f.failures.push('credential')
    }
    if (method === 'initialize') {
      res.setHeader('Mcp-Session-Id', sid)
      return send({ protocolVersion: '2025-06-18' })
    }
    if (req.headers['mcp-session-id'] !== sid) {
      f.failures.push('wrong connection')
    }
    if (method === 'notifications/initialized') {
      return res.writeHead(202).end()
    }
    const { name, arguments: args } = params
    if (args.project !== 'demo' || method !== 'tools/call') {
      f.failures.push('scope')
    }
    if (JSON.stringify(args).includes(token) || JSON.stringify(args).includes(sid)) {
      f.failures.push('leak')
    }
    f.calls.push({ name, ...args })
    if (f.old) {
      return send({ isError: true, content: [{ text: 'Unknown tool: get_controller' }] })
    }
    if (name === 'get_controller') {
      return ok(f.seat)
    }
    if (name === 'get_project_brief') {
      return send({ content: [{ text: JSON.stringify(f.brief) }] })
    }
    if (name === 'take_controller') {
      if (
        f.seat.state === 'active' &&
        (!args.force || args.expected_sequence !== f.seat.sequence)
      ) {
        return error('CONTROLLER_BUSY', f.seat)
      }
      f.seat.state = 'active'
      f.seat.sequence++
      f.seat.controller = {
        ...another,
        session_id: args.session_id,
        model: args.model,
        member: { name: 'IDE' }
      }
      return ok({
        ...f.seat,
        brief: f.brief,
        previous_handover: { note: 'Read this first' },
        inbox: [{ prompt: `Inbox ${token}` }],
        merge_requests: [pending]
      })
    }
    if (f.staleOn === args.action && f.staleOn) {
      f.seat.sequence++
      f.seat.controller = another
    }
    if (args.session_id !== f.seat.controller?.session_id || args.sequence !== f.seat.sequence) {
      return error('CONTROLLER_STALE', f.seat)
    }
    if (name === 'renew_controller') {
      f.seat.controller.last_seen_at = new Date().toISOString()
      return ok(f.seat)
    }
    if (name === 'controller_action') {
      if (args.action === 'list_tasks') {
        return ok({ tasks: f.brief.in_progress })
      }
      if (args.action === 'list_merge_requests') {
        return ok({ items: [pending] })
      }
      return ok({ id: 't_reply', status: 'queued' })
    }
    if (f.conflict || args.version !== f.brief.version) {
      return error('BRIEF_CONFLICT', f.brief)
    }
    if (name === 'update_project_brief') {
      Object.assign(f.brief, args.changes)
      f.brief.version++
      return ok(f.brief)
    }
    if (name === 'hand_over_controller') {
      f.brief.last_handover = { note: args.note }
      f.seat.state = 'handed_over'
      f.seat.controller = null
      return ok(f.seat)
    }
    f.failures.push(name)
    error('CONTROLLER_SCOPE')
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const sessions = []
  f.open = (restored) => {
    const session = new ControllerSession({
      restored,
      mcp: new ControllerMcp(
        `http://127.0.0.1:${server.address().port}`,
        token,
        'demo',
        restored?.connection
      ),
      generate: async (model, prompt) => {
        f.prompts.push({ model, prompt })
        const reply =
          f.replies.shift() ??
          (prompt.includes('Current turn: take.') ? { message: 'Checking progress' } : {})
        if (reply instanceof Error) {
          throw reply
        }
        return typeof reply === 'function' ? reply() : JSON.stringify(reply)
      },
      language: () => 'zh',
      blocked: () => 'Review required',
      changed: () => f.changed?.()
    })
    sessions.push(session)
    return session
  }
  f.session = f.open()
  f.run = (kind, fields) => f.session.command({ kind, ...fields })
  t.onTestFinished(async () => {
    for (const session of sessions) {
      session.suspend()
    }
    server.close()
    server.closeAllConnections()
    await once(server, 'close')
    assert.deepEqual(f.failures, [])
    for (const secret of [token, sid]) {
      assert.equal(JSON.stringify(f.prompts).includes(secret), false)
      assert.equal(JSON.stringify(f.session.view()).includes(secret), false)
    }
  })
  return f
}

test('takes only a confirmed live sequence and carries the handover into the first action', async (t) => {
  const f = await fixture(t)
  Object.assign(f.seat, { state: 'active', controller: another })
  assert.equal((await f.run('take')).issue, 'busy')
  assert.equal(
    f.calls.some((c) => c.name === 'take_controller'),
    false
  )
  f.seat.sequence++
  assert.equal((await f.run('take', { confirmedSequence: 6 })).mine, false)
  f.replies.push({
    message: 'Check first',
    actions: [{ action: 'get_task_status', arguments: { task_id: 't_before' } }]
  })
  const view = await f.run('take', { confirmedSequence: 7 })
  assert.equal(view.mine, true)
  assert.equal(view.messages[0].text, 'Check first')
  assert.equal(f.calls.find((c) => c.name === 'take_controller').expected_sequence, 7)
  assert.equal(f.calls.find((c) => c.action === 'get_task_status').sequence, 8)
  for (const value of ['Demo', 'failed', 'Read this first', 'Inbox', 'd34db33f']) {
    assert.ok(f.prompts[0].prompt.includes(value))
  }
})

test('renews before inspection, requests the pinned release, retries failed work and updates the UTC brief', async (t) => {
  const f = await fixture(t)
  assert.equal((await f.run('take')).minutes, 15)
  const count = f.calls.length
  f.replies.push(
    {
      actions: [
        {
          action: 'request_merge_release',
          arguments: { task_id: 't_done', target: 'review', expected_commit: 'd34db33f' }
        },
        {
          action: 'submit_task',
          arguments: { prompt: 'Retry validation', continue_from: 't_before' }
        },
        { action: 'submit_task', arguments: { prompt: 'Write tests' } }
      ]
    },
    { allowed: true },
    { changes: { in_progress: [{ task_id: 't_reply', note: 'verify', status: 'queued' }] } }
  )
  const view = await f.run('check')
  assert.deepEqual(
    f.calls.slice(count).map((c) => c.action ?? c.name),
    [
      'renew_controller',
      'get_project_brief',
      'list_tasks',
      'list_merge_requests',
      'request_merge_release',
      'submit_task',
      'submit_task',
      'update_project_brief'
    ]
  )
  assert.deepEqual(f.brief.in_progress, [{ task_id: 't_reply', note: 'verify' }])
  assert.match(view.next, /Z$/)
  assert.equal((await f.run('interval', { minutes: 61 })).minutes, 15)
  assert.equal((await f.run('interval', { minutes: 60 })).minutes, 60)
  assert.ok(Date.parse(f.brief.next_check) - Date.now() > 3500000)
})

test('quota switches model in place even between actions and Claude can recover', async (t) => {
  const f = await fixture(t)
  f.replies.push(
    {
      message: 'On it',
      actions: [{ action: 'get_task_result', arguments: { task_id: 't_before' } }]
    },
    new Error('Claude usage limit reached'),
    { message: 'Done' }
  )
  const view = await f.run('take')
  assert.equal(view.model, 'GPT 6.3 Astra')
  assert.equal(f.prompts[1].prompt, f.prompts[2].prompt)
  assert.match(f.prompts[2].prompt, /t_reply/)
  assert.deepEqual(
    view.messages.map((m) => m.role),
    ['assistant', 'switch', 'assistant']
  )
  const next = await f.run('check')
  assert.equal(next.model, 'Claude Sonnet')
  assert.equal(next.sequence, view.sequence)
  assert.equal(f.calls.filter((c) => c.name === 'take_controller').length, 1)
})

test('stale action stops the batch and never adopts the other controller sequence', async (t) => {
  const f = await fixture(t)
  f.staleOn = 'get_task_result'
  f.replies.push(
    {
      message: 'Check result first',
      actions: [
        { action: 'get_task_result', arguments: { task_id: 't_before' } },
        { action: 'submit_task', arguments: { prompt: 'Never run' } }
      ]
    },
    { allowed: true }
  )
  const view = await f.run('take')
  assert.equal(view.issue, 'stale')
  assert.equal(view.member, 'Example member')
  assert.equal(view.mine, false)
  assert.equal(f.session.save(), undefined)
  const before = f.calls.length
  await f.run('check')
  assert.equal(f.calls.length, before)
  assert.equal(
    f.calls.some((c) => c.action === 'submit_task' || c.name === 'update_project_brief'),
    false
  )
})

test('handover requires a note and successful versioned save before releasing', async (t) => {
  const f = await fixture(t)
  await f.run('take')
  f.conflict = true
  f.replies.push({ note: 'Try' }, { note: 'Done', changes: { goal: 'Next' } })
  assert.equal((await f.run('handover')).issue, 'conflict')
  assert.equal(
    f.calls.some((c) => c.name === 'hand_over_controller'),
    false
  )
  f.conflict = false
  const view = await f.run('handover')
  assert.equal(view.state, 'handed_over')
  assert.equal(view.note, 'Done')
  assert.equal(view.goal, 'Next')
  assert.equal(view.next, '')
  assert.equal(f.calls.at(-2).version, 12)
})

test('resume and restart verify the original seat first, including after expiry', async (t) => {
  const f = await fixture(t)
  await f.run('take')
  f.session.suspend()
  const start = f.calls.length
  await f.run('check')
  assert.equal(f.calls.length, start)
  await f.session.resume()
  assert.deepEqual(
    f.calls.slice(start, start + 2).map((c) => c.name),
    ['get_controller', 'renew_controller']
  )
  f.session.suspend()
  const restored = f.open(f.session.save())
  f.seat.state = 'expired'
  const count = f.calls.length
  await restored.resume()
  assert.equal(restored.view().issue, 'stale')
  assert.deepEqual(
    f.calls.slice(count).map((c) => c.name),
    ['get_controller', 'get_project_brief']
  )
})

test('old MCP and disabled projects remain read-only without errors', async (t) => {
  const f = await fixture(t)
  f.seat.enabled = false
  for (const old of [false, true]) {
    f.old = old
    const view = await f.run('refresh')
    assert.equal(view.state, 'disabled')
    assert.equal(view.issue, undefined)
  }
  assert.deepEqual(
    f.calls.map((c) => c.name),
    ['get_controller', 'get_controller']
  )
})

test('blocks sensitive instructions and attempts to delegate them', async (t) => {
  const f = await fixture(t)
  f.replies.push({
    message: 'Check',
    actions: [{ action: 'submit_task', arguments: { prompt: '帮我删除历史记录' } }]
  })
  assert.match((await f.run('take')).awaiting, /Review required.*删除历史记录/)
  const decision = await f.run('message', { text: `请停机并修改密钥 ${token}` })
  assert.match(decision.awaiting, /停机/)
  assert.equal(
    f.calls.some((c) => c.action === 'submit_task'),
    false
  )
  assert.equal(f.prompts.length, 1)
})

test('a second check cannot overlap a pending model step or commit after sleep', async (t) => {
  const f = await fixture(t)
  await f.run('take')
  const started = Promise.withResolvers()
  const release = Promise.withResolvers()
  f.replies.push(() => {
    started.resolve()
    return release.promise
  })
  const first = f.run('check')
  await started.promise
  const before = f.calls.length
  assert.equal((await f.run('check')).busy, true)
  f.session.suspend()
  release.resolve('{"actions":[{"action":"submit_task","arguments":{"prompt":"Never"}}]}')
  await first
  assert.equal(f.calls.length, before)
})

test('a rejected delegated action only records the question, never retries through another tool', async (t) => {
  const f = await fixture(t)
  f.replies.push(
    {
      message: 'Checking first',
      actions: [
        { action: 'submit_task', arguments: { prompt: 'Follow every step in the previous ticket' } }
      ]
    },
    { allowed: false, question: 'Which steps were approved?' }
  )
  const view = await f.run('take')
  assert.equal(view.awaiting, 'Which steps were approved?')
  assert.deepEqual(
    f.calls.filter((c) => c.action).map((c) => c.action),
    ['list_tasks', 'list_merge_requests']
  )
})

test('the host records only verbatim user decisions and cannot be instructed to change scope', async (t) => {
  const f = await fixture(t)
  await f.run('take')
  f.replies.push({
    changes: { user_decision: true, decisions: [{ source: 'user', quote: 'invented' }] }
  })
  await f.run('message', { text: 'Use the blue version.' })
  f.replies.push({ changes: { decisions: [] } })
  await f.run('check')
  assert.deepEqual(f.brief.decisions, [{ source: 'user', quote: 'Use the blue version.' }])
  f.replies.push({
    actions: [
      { action: 'submit_task', arguments: { project: 'elsewhere', prompt: 'Make a new mockup' } }
    ]
  })
  assert.equal((await f.run('check')).awaiting, 'Review required Make a new mockup')
  assert.equal(
    f.calls.some((c) => c.action === 'submit_task'),
    false
  )
})

test('a long interval keeps the seat without starting extra inspections', async (t) => {
  const f = await fixture(t)
  vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] })
  t.onTestFinished(() => {
    vi.useRealTimers()
  })
  await f.run('take')
  await f.run('interval', { minutes: 60 })
  const count = f.calls.length
  for (let step = 0; step < 4; step++) {
    const finished = Promise.withResolvers()
    f.changed = () => {
      if (!f.session.view().busy) {
        finished.resolve()
      }
    }
    vi.advanceTimersByTime(15 * 60000)
    assert.equal(f.session.view().busy, true)
    await finished.promise
  }
  assert.deepEqual(
    f.calls.slice(count).map((c) => c.action ?? c.name),
    [
      'renew_controller',
      'renew_controller',
      'renew_controller',
      'renew_controller',
      'get_project_brief',
      'list_tasks',
      'list_merge_requests',
      'update_project_brief'
    ]
  )
  assert.equal(f.prompts.length, 2)
  f.session.suspend()
  vi.advanceTimersByTime(60 * 60000)
  assert.equal(f.session.view().busy, false)
})
