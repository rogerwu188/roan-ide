import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { normalizeCommandPositionals, parseArgs, validateCommandAndFlags } from '../arguments/args'
import { specPaths } from '../discovery/command-spec'
import { COMMAND_SPECS } from '../specs'
import { tryComputePool } from './compute-pool'

const request = vi.fn<typeof fetch>()
const launch = ['agent', 'launch', '--agent', 'claude', '--prompt', 'Review']

function run(...argv: string[]) {
  const parsed = normalizeCommandPositionals(
    COMMAND_SPECS,
    parseArgs(argv, COMMAND_SPECS.flatMap(specPaths), COMMAND_SPECS)
  )
  validateCommandAndFlags(COMMAND_SPECS, parsed)
  return tryComputePool(parsed.commandPath, parsed.flags)
}

beforeEach(() => {
  vi.stubEnv('ROAN_ENVIRONMENT', '')
  vi.stubEnv('ROAN_PAIRING_CODE', '')
  vi.stubEnv('ROAN_SCHEDULER_URL', 'https://scheduler.example.test/')
  vi.stubEnv('AR_KEY', 'test-only')
  vi.stubEnv('AR_PROJECT', 'demo')
  vi.stubGlobal('fetch', request.mockReset())
  vi.spyOn(console, 'log').mockImplementation(() => {})
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
})

it('sends new prompts to the pool once without using a desktop runtime', async () => {
  request.mockResolvedValueOnce(Response.json({ id: 't_demo' }))
  expect(await run(...launch, '--project', 'docs', '--json')).toBe(true)
  expect(request).toHaveBeenCalledTimes(1)
  const [url, init] = request.mock.calls[0]
  expect(url).toBe('https://scheduler.example.test/v1/tasks')
  expect(init).toMatchObject({
    method: 'POST',
    redirect: 'error',
    headers: { Authorization: 'Bearer test-only' }
  })
  expect(JSON.parse(String(init?.body))).toMatchObject({
    project: 'docs',
    prompt: 'Review',
    adapter: 'claude_code'
  })
  expect(JSON.parse(vi.mocked(console.log).mock.calls[0][0])).toMatchObject({
    ok: true,
    result: { id: 't_demo', environment: 'pool' }
  })
})

it('keeps the remote checkout and branch without granting push', async () => {
  request.mockResolvedValueOnce(Response.json({ id: 't_checkout' }))
  expect(
    await run(
      'worktree',
      'create',
      '--name',
      'Review',
      '--repo',
      'team/docs',
      '--base-branch',
      'next',
      '--agent',
      'codex',
      '--prompt',
      'Check changes'
    )
  ).toBe(true)
  expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toMatchObject({
    project: 'demo',
    repo: 'team/docs',
    base_ref: 'next',
    push: false,
    adapter: 'codex'
  })
})

it('creates project schedules and runs pool automations without rerouting IDE UUIDs', async () => {
  request.mockResolvedValueOnce(Response.json({ id: 'a_weekly' }))
  expect(
    await run(
      'automations',
      'create',
      '--name',
      'Review',
      '--prompt',
      'Check',
      '--trigger',
      'weekly',
      '--day',
      '0',
      '--time',
      '8:30'
    )
  ).toBe(true)
  const [url, init] = request.mock.calls[0]
  expect(url).toBe('https://scheduler.example.test/v1/automations')
  expect(JSON.parse(String(init?.body))).toMatchObject({
    project: 'demo',
    schedule: { type: 'weekly', weekday: 7, time: '08:30' }
  })
  request.mockResolvedValueOnce(Response.json({ task_id: 't_manual' }))
  expect(await run('automations', 'run', 'a_weekly')).toBe(true)
  expect(request.mock.calls[1][0]).toBe(
    'https://scheduler.example.test/v1/automations/a_weekly/run'
  )
  expect(await run('automations', 'run', '497bafa9-5a97-4f85-9e48-2b211b8f31fa')).toBe(false)
})

it('preserves host selection and replay ownership, rejecting incompatible pool flags', async () => {
  for (const selector of ['--worktree', '--environment', '--retry-launch']) {
    expect(await run(...launch, selector, 'existing')).toBe(false)
  }
  expect(await run('agent', 'launch', '--agent', 'codex')).toBe(false)
  expect(await run('worktree', 'create', '--name', 'docs')).toBe(false)
  await expect(run(...launch, '--environment', 'pool', '--worktree', 'active')).rejects.toThrow(
    /host/
  )
  expect(request).not.toHaveBeenCalled()
})

it('never resubmits on failure or sends credentials to an insecure scheduler', async () => {
  request.mockResolvedValueOnce(new Response(null, { status: 403 }))
  await expect(run(...launch)).rejects.toThrow(/403/)
  vi.stubEnv('AR_KEY', '')
  await expect(run(...launch)).rejects.toThrow(/AR_KEY/)
  vi.stubEnv('AR_KEY', 'test-only')
  vi.stubEnv('ROAN_SCHEDULER_URL', 'http://external.example.test')
  await expect(run(...launch)).rejects.toThrow(/HTTPS/)
  expect(request).toHaveBeenCalledTimes(1)
})

it('respects configured IDE hosts and supports an explicit pool override', async () => {
  vi.stubEnv('ROAN_ENVIRONMENT', 'remote-ide')
  expect(await run(...launch)).toBe(false)
  request.mockResolvedValueOnce(Response.json({ id: 't_override' }))
  expect(await run(...launch, '--environment', 'pool')).toBe(true)
  expect(request).toHaveBeenCalledTimes(1)
})

it.each([
  ['worktree', 'create', '--name', 'Docs', '--agent', 'codex', '--prompt', 'Review'],
  ['automations', 'run', 'a_weekly']
])('returns a quota refusal for %s without retrying on a different source', async (...args) => {
  const error_msg = '额度已用完。总额度 $50.00（官方计价），请联系管理员增加额度。'
  request.mockResolvedValueOnce(
    Response.json(
      {
        detail: { error_code: 'MEMBER_QUOTA_EXHAUSTED', error_msg }
      },
      { status: 402 }
    )
  )
  await expect(run(...args)).rejects.toThrow(error_msg)
  expect(request).toHaveBeenCalledTimes(1)
})
