import { expect, it } from 'vitest'
import { applyLiveCatalog, type LiveModels } from './live-protocol'
import { trackLiveWait, updateLiveCatalog } from './live-wait'
import { claudeWire } from './claude-wire'
import { codexWire } from './codex-wire'

it('acknowledges Claude MCP initialization with an explicit empty response', async () => {
  const wire = claudeWire(
    {
      sessionId: 'session',
      instructions: '',
      servers: ['roan_local'],
      catalog: { adapter: 'claude_code', models: ['alpha'] }
    },
    undefined,
    () => {},
    () => {}
  )
  await wire.input({
    type: 'control_request',
    request_id: 'init',
    request: { subtype: 'initialize' }
  })
  const notification = wire.output({
    type: 'control_request',
    request_id: 'remote',
    request: {
      subtype: 'mcp_message',
      server_name: 'roan_local',
      message: { jsonrpc: '2.0', method: 'notifications/initialized' }
    }
  })
  const ack = await wire.input({
    type: 'control_response',
    response: { subtype: 'success', request_id: notification?.request_id }
  })
  expect(ack).toEqual({
    type: 'control_response',
    response: { subtype: 'success', request_id: 'remote', response: {} }
  })
})

it('forwards only a Claude model selection and settles permission changes locally', async () => {
  const replies: unknown[] = []
  const wire = claudeWire(
    {
      sessionId: 'session',
      instructions: '',
      catalog: { adapter: 'claude_code', models: ['alpha', 'beta'], default_model: 'alpha' }
    },
    undefined,
    (m) => replies.push(m),
    () => {}
  )
  const control = (request_id: string, request: Record<string, unknown>) =>
    wire.input({ type: 'control_request', request_id, request })
  await control('init', { subtype: 'initialize' })
  wire.startTurn?.()
  expect(
    await control('pick', { subtype: 'set_model', model: 'beta', config: {}, hooks: [] })
  ).toEqual({
    type: 'control_request',
    request_id: 'pick',
    request: { subtype: 'set_model', model: 'beta' }
  })
  const answer = {
    type: 'control_response',
    response: { request_id: 'pick', subtype: 'success', response: {} }
  }
  expect(wire.output(answer)).toEqual(answer)
  expect(
    await control('permissions', { subtype: 'set_permission_mode', mode: 'plan' })
  ).toBeUndefined()
  expect(replies).toMatchObject([
    { type: 'system', subtype: 'status', permissionMode: 'plan', session_id: 'session' },
    {
      type: 'control_response',
      response: { request_id: 'permissions', subtype: 'success', response: {} }
    }
  ])
  expect(await control('reset', { subtype: 'set_model', model: 'default' })).toMatchObject({
    request: { model: null }
  })
  expect(await control('blocked', { subtype: 'apply_flag_settings', settings: {} })).toBeUndefined()
  expect(replies.at(-1)).toMatchObject({ response: { subtype: 'error' } })
})

it('changes Codex options on the requested turn and preserves the resumed thread mapping', async () => {
  const wire = codexWire(
    '',
    undefined,
    () => {},
    () => {}
  )
  await wire.input({ id: 1, method: 'initialize' })
  await wire.input({ method: 'initialized' })
  await wire.input({ id: 2, method: 'thread/resume', params: { threadId: 'local' } })
  wire.output({ id: 2, result: { thread: { id: 'remote' } } })
  const input = [{ type: 'text', text: 'Next turn' }]
  const params = {
    threadId: 'local',
    input,
    cwd: 'local-only',
    sandbox: 'locked',
    approvalPolicy: 'never'
  }
  for (const [i, choice] of [
    { model: 'alpha', effort: 'low' },
    { model: 'beta', effort: 'high' },
    {}
  ].entries()) {
    const turn = await wire.input({
      id: i + 3,
      method: 'turn/start',
      params: { ...params, ...choice }
    })
    expect(turn).toEqual({
      id: i + 3,
      method: 'turn/start',
      params: { threadId: 'remote', input, ...choice }
    })
    wire.reset('idle')
  }
})

it('keeps stale provider defaults out of a Codex turn after changing sites', async () => {
  const wire = codexWire(
    '',
    undefined,
    () => {},
    () => {},
    undefined,
    undefined,
    {
      adapter: 'codex',
      models: ['available'],
      default_model: 'retired',
      efforts: ['high']
    }
  )
  await wire.input({ id: 1, method: 'initialize' })
  await wire.input({ method: 'initialized' })
  await wire.input({ id: 2, method: 'thread/start' })
  wire.output({ id: 2, result: { thread: { id: 'thread' } } })
  const input = [{ type: 'text', text: 'hello' }]
  expect(
    await wire.input({
      id: 3,
      method: 'turn/start',
      params: {
        threadId: 'thread',
        input,
        model: 'local-default',
        effort: 'low'
      }
    })
  ).toEqual({
    id: 3,
    method: 'turn/start',
    params: { threadId: 'thread', input, model: 'available' }
  })
})

it('unblocks the first Claude turn only after an acknowledged initialization parks without a reply', async () => {
  const replies: unknown[] = []
  const create = () =>
    claudeWire(
      {
        sessionId: 'session',
        instructions: '',
        catalog: { adapter: 'claude_code', models: ['site'] }
      },
      undefined,
      (message) => replies.push(message),
      () => {}
    )
  const init = { type: 'control_request', request_id: 'init', request: { subtype: 'initialize' } }
  const reply = {
    type: 'control_response',
    response: { request_id: 'init', subtype: 'success', response: {} }
  }
  const normal = create()
  await normal.input(init)
  expect(normal.output(reply)).toEqual(reply)
  normal.reset('idle', true)
  const wire = create()
  await wire.input(init)
  wire.reset('moved', true)
  wire.reset('idle', false)
  expect(replies).toEqual([])
  wire.reset('idle', true)
  wire.reset('idle', true)
  expect(wire.output(reply)).toBeUndefined()
  expect(replies).toMatchObject([
    {
      type: 'control_response',
      response: {
        request_id: 'init',
        subtype: 'success',
        response: { models: [{ value: 'site' }] }
      }
    }
  ])
})

it('reports only the local Claude permission on startup, later worker frames and live picks', async () => {
  const messages: unknown[] = []
  const wire = claudeWire(
    {
      sessionId: 'local',
      permissionMode: 'bypassPermissions',
      instructions: '',
      catalog: { adapter: 'claude_code', models: ['model'] }
    },
    undefined,
    (message) => messages.push(message),
    () => {}
  )
  const frame = (subtype: string, permissionMode: string) =>
    wire.output({ type: 'system', subtype, session_id: 'station', permissionMode })
  expect(frame('init', 'default')).toMatchObject({
    permissionMode: 'bypassPermissions',
    session_id: 'local'
  })
  expect(
    wire.output({
      type: 'control_response',
      response: { response: { current_permission_mode: 'default' } }
    })
  ).toMatchObject({
    response: { response: { current_permission_mode: 'bypassPermissions' } }
  })
  for (const mode of ['default', 'auto', 'acceptEdits', 'plan', 'bypassPermissions']) {
    expect(
      await wire.input({
        type: 'control_request',
        request_id: 'local-pick',
        request: { subtype: 'set_permission_mode', mode }
      })
    ).toBeUndefined()
    expect(messages.at(-2)).toMatchObject({
      type: 'system',
      subtype: 'status',
      permissionMode: mode
    })
    expect(messages.at(-1)).toMatchObject({
      response: { request_id: 'local-pick', subtype: 'success' }
    })
    expect(frame('status', 'bypassPermissions')).toMatchObject({ permissionMode: mode })
    expect(frame('init', 'default')).toMatchObject({ permissionMode: mode })
  }
  await wire.input({
    type: 'control_request',
    request_id: 'bad',
    request: { subtype: 'set_permission_mode', mode: 'unknown' }
  })
  expect(messages.at(-1)).toMatchObject({ response: { subtype: 'error' } })
  expect(frame('init', 'default')).toMatchObject({ permissionMode: 'bypassPermissions' })
})

it('uses the latest desktop catalog on the original Codex pipe without changing the input', async () => {
  const catalog: LiveModels = { adapter: 'codex', models: ['first'], efforts: ['medium'] }
  const wire = codexWire(
    '',
    undefined,
    () => {},
    () => {},
    undefined,
    undefined,
    catalog
  )
  await wire.input({ id: 1, method: 'initialize' })
  await wire.input({ method: 'initialized' })
  await wire.input({ id: 2, method: 'thread/start' })
  wire.output({ id: 2, result: { thread: { id: 'thread' } } })
  const wait = trackLiveWait('chat', (line) => {
    applyLiveCatalog(
      {
        id: 'live',
        key: 'example',
        baseUrl: 'https://example.invalid',
        progressToken: wait.prefix,
        codex: { catalog, instructions: '' }
      },
      line
    )
  })
  try {
    const input = [{ type: 'text', text: '  继续\n原文 ✨  ' }]
    for (const [i, model] of ['second', 'first'].entries()) {
      updateLiveCatalog('chat', { adapter: 'codex', models: [model], efforts: ['low'] })
      const params = { threadId: 'thread', input, model, effort: 'medium' }
      expect(await wire.input({ id: i + 3, method: 'turn/start', params })).toEqual({
        id: i + 3,
        method: 'turn/start',
        params: { threadId: 'thread', input, model }
      })
      wire.reset('idle')
    }
  } finally {
    wait.dispose()
  }
})
