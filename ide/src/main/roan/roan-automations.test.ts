import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { requestAutomation } from './roan-automations'
import type { PoolDefinition } from '../../shared/roan/automations'

const credentials = vi.hoisted(() => ({ key: 'fixture-token', email: 'test@example.invalid' }))
vi.mock('./roan-settings', () => ({
  readRoanSettings: () => ({}),
  resolveRoanBaseUrl: () => 'https://scheduler.invalid'
}))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: async () => credentials,
  redactKey: (text: string) => text
}))

const input: PoolDefinition = {
  project: 'studio',
  name: 'Health',
  prompt: 'Review changes',
  task_type: 'coding',
  repo: 'studio/app',
  base_ref: 'main',
  schedule: { type: 'weekdays', time: '09:30' }
}

beforeEach(() => {
  credentials.key = 'fixture-token'
})
afterEach(() => {
  vi.unstubAllGlobals()
})

it('round trips an authenticated schedule, partial edits and paged runs without sending credentials in the definition', async () => {
  let plan: Record<string, unknown> | null = null
  const runs: { task_id: string; status: string }[] = []
  vi.stubGlobal('fetch', async (raw: string, init: RequestInit) => {
    const url = new URL(raw)
    const method = init.method
    if (
      url.origin !== 'https://scheduler.invalid' ||
      new Headers(init.headers).get('Authorization') !== 'Bearer fixture-token'
    ) {
      return new Response(null, { status: 401 })
    }
    const json = typeof init.body === 'string' ? JSON.parse(init.body) : undefined
    if (url.pathname === '/v1/automations') {
      if (method === 'POST') {
        plan = { ...json, id: 'a_test', enabled: true }
        return Response.json(plan, { status: 201 })
      }
      if (method === 'GET') {
        return Response.json({ automations: plan ? [plan] : [], max_enabled_per_user: 20 })
      }
    }
    if (plan && url.pathname === '/v1/automations/a_test') {
      if (method === 'GET') {
        return Response.json(plan)
      }
      if (method === 'PATCH') {
        plan = { ...plan, ...json }
        return Response.json(plan)
      }
      if (method === 'DELETE') {
        plan = null
        return Response.json({ deleted: 'a_test' })
      }
    }
    if (method === 'GET' && url.pathname === '/v1/automations/a_test/runs') {
      const offset = Number(url.searchParams.get('offset'))
      const end = offset + Number(url.searchParams.get('limit'))
      return Response.json({ runs: runs.slice(offset, end), has_more: end < runs.length })
    }
    if (method === 'POST' && init.body === undefined && plan) {
      switch (url.pathname) {
        case '/v1/automations/a_test/pause':
          plan.enabled = false
          return Response.json(plan)
        case '/v1/automations/a_test/resume':
          plan.enabled = true
          return Response.json(plan)
        case '/v1/automations/a_test/run':
          runs.unshift({ task_id: `t_${runs.length + 1}`, status: 'submitted' })
          return Response.json(runs[0])
      }
    }
    return new Response(null, { status: 404 })
  })

  const id = 'a_test'
  expect((await requestAutomation({ action: 'create', body: input })).data).toEqual({
    ...input,
    id,
    enabled: true
  })
  await requestAutomation({
    action: 'update',
    id,
    body: { repo: null, base_ref: null, schedule: { type: 'weekly', weekday: 7, time: '00:00' } }
  })
  expect((await requestAutomation({ action: 'get', id })).data).toEqual({
    ...input,
    id,
    enabled: true,
    repo: null,
    base_ref: null,
    schedule: { type: 'weekly', weekday: 7, time: '00:00' }
  })
  await requestAutomation({ action: 'pause', id })
  expect((await requestAutomation({ action: 'list' })).data?.automations[0]?.enabled).toBe(false)
  expect((await requestAutomation({ action: 'run', id })).data?.task_id).toBe('t_1')
  expect((await requestAutomation({ action: 'resume', id })).data?.enabled).toBe(true)
  await requestAutomation({ action: 'run', id })
  expect((await requestAutomation({ action: 'runs', id, limit: 1, offset: 0 })).data).toEqual({
    runs: [{ task_id: 't_2', status: 'submitted' }],
    has_more: true
  })
  expect((await requestAutomation({ action: 'runs', id, limit: 1, offset: 1 })).data).toEqual({
    runs: [{ task_id: 't_1', status: 'submitted' }],
    has_more: false
  })
  await requestAutomation({ action: 'delete', id })
  expect((await requestAutomation({ action: 'list' })).data?.automations).toEqual([])
})

it('keeps missing routes distinct from permission failures and hidden schedules', async () => {
  vi.stubGlobal('fetch', async (raw: string, init: RequestInit) => {
    if (init.method === 'POST') {
      return Response.json({ detail: { error_code: 'PROJECT_FORBIDDEN' } }, { status: 403 })
    }
    return Response.json(
      raw.endsWith('/a_private')
        ? { detail: { error_code: 'AUTOMATION_NOT_FOUND' } }
        : { detail: 'Not Found' },
      { status: 404 }
    )
  })
  expect(await requestAutomation({ action: 'list' })).toMatchObject({
    status: 404,
    errorCode: 'HTTP_404'
  })
  expect(await requestAutomation({ action: 'get', id: 'a_private' })).toMatchObject({
    status: 404,
    errorCode: 'AUTOMATION_NOT_FOUND'
  })
  expect(await requestAutomation({ action: 'run', id: 'a_private' })).toMatchObject({
    status: 403,
    errorCode: 'PROJECT_FORBIDDEN'
  })
})

it('refuses writes across accounts, unauthenticated calls, unsafe paths and credential-bearing repositories before dispatch', async () => {
  let sent = false
  vi.stubGlobal('fetch', async () => {
    sent = true
    return Response.json({})
  })
  expect(
    (await requestAutomation({ action: 'create', body: input, expectedOwner: 'previous' }))
      .errorCode
  ).toBe('ROAN_ACCOUNT_CHANGED')
  expect(
    (
      await requestAutomation({
        action: 'update',
        id: 'a_test',
        body: { repo: 'https://secret@example.invalid/app' }
      })
    ).errorCode
  ).toBe('BAD_REPO')
  expect((await requestAutomation({ action: 'delete', id: '../tasks/t_test' })).status).toBe(400)
  credentials.key = ''
  expect((await requestAutomation({ action: 'list' })).errorCode).toBe('ROAN_NOT_LOGGED_IN')
  expect(sent).toBe(false)
})

it('preserves the site explanation when a manual run has no member quota', async () => {
  const error_msg = '额度已用完。总额度 $50.00（官方计价），请联系管理员增加额度。'
  vi.stubGlobal('fetch', async () =>
    Response.json(
      {
        error_code: 'MEMBER_QUOTA_EXHAUSTED',
        error_msg
      },
      { status: 402 }
    )
  )
  expect(await requestAutomation({ action: 'run', id: 'a_test' })).toMatchObject({
    ok: false,
    status: 402,
    errorCode: 'MEMBER_QUOTA_EXHAUSTED',
    errorMsg: error_msg
  })
})
