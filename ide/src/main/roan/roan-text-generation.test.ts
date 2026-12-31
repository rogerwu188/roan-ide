import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { buildCommitMessagePrompt } from '../../shared/source-control/ai/generation/commit-message-generation'
import {
  generateBranchName,
  generateCommitMessage,
  generatePullRequestFields
} from '../text-generation/requests/source-control-text-generation-requests'
import { generateJiraIssueSummaryFromContext } from '../text-generation/requests/jira-issue-summary-text-generation'
import { prepareSourceControlGenerationEnv } from '../text-generation/execution/commit-message-agent-environment'
import { cancelLocalGeneration } from '../text-generation/execution/source-control-generation-lanes'
import { generatePoolText } from './roan-text-generation'
import { guardRoanRpc, installRoanNativeGuard } from './roan-native-guard'
import {
  activeExecution,
  changeNativeExecution,
  resetNativeExecution
} from './roan-execution-session'
import { loadRoanKey } from './roan-keychain'

vi.mock('electron', () => ({ app: { getPath: () => '/synthetic' } }))
vi.mock('./roan-keychain', () => ({
  loadRoanKey: vi.fn(async () => ({ key: 'synthetic', source: 'env' })),
  redactKey: (message: string) => message
}))
vi.mock('./roan-settings', () => ({
  readRoanSettings: () => ({}),
  resolveRoanBaseUrl: () => 'https://scheduler.example.invalid'
}))

const target = { kind: 'local', cwd: '/private/repo', laneId: 'this-run' } as const
const context = { branch: 'topic', stagedSummary: 'main.ts', stagedPatch: '+const value = 3' }
const claude = { agentId: 'claude', model: 'sonnet' } as const
const codex = { agentId: 'codex', model: 'default' } as const
const spawnAgent = () => {
  throw new Error('Local agent must not start')
}
const run = () => generateCommitMessage({ context, params: claude, target, spawnAgent })
const requests: Record<string, unknown>[] = []
const cancellations: string[] = []
let restore: () => void
let reply: Record<string, unknown>
let accepted: () => void

beforeEach(() => {
  restore = installRoanNativeGuard(
    async () => {
      throw new Error('denied')
    },
    () => (activeExecution() ? undefined : generatePoolText)
  )
  requests.length = 0
  cancellations.length = 0
  accepted = () => {}
  reply = { status: 'succeeded', result: { final_text: 'Set value to three' } }
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const path = new URL(url).pathname
    if (path === '/v1/models') {
      return Response.json({
        adapters: [
          { adapter: 'claude_code', models: ['claude-opus-5', 'claude-haiku-4'] },
          { adapter: 'codex', models: ['gpt-6', 'gpt-6-mini'], reasoning_efforts: ['low', 'high'] }
        ]
      })
    }
    if (path === '/v1/tasks' && init.method === 'POST') {
      requests.push(JSON.parse(String(init.body)))
      return Response.json({ id: 'task-1', status: 'queued' })
    }
    if (path === '/v1/tasks/task-1/cancel') {
      cancellations.push(path)
      return Response.json({})
    }
    if (path === '/v1/tasks/task-1') {
      accepted()
      return Response.json({ id: 'task-1', ...reply })
    }
    throw new Error('Unexpected request')
  })
})
afterEach(() => {
  restore()
  resetNativeExecution()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('uses the pool for the original prompts and returns the four parsed results', async () => {
  const prepareForClaudeLaunch = vi.fn().mockRejectedValue(new Error('No personal account'))
  expect(await prepareSourceControlGenerationEnv('claude', { prepareForClaudeLaunch })).toEqual({
    ok: true
  })
  expect(prepareForClaudeLaunch).not.toHaveBeenCalled()
  expect(await run()).toMatchObject({ success: true, message: 'Set value to three' })
  expect(requests[0]).toMatchObject({
    prompt: buildCommitMessagePrompt(context, ''),
    adapter: 'claude_code',
    model: 'claude-haiku-4',
    allow_dispatch_tools: false
  })
  const fields = { title: 'Fix startup', body: 'Explain the fix', draft: false, base: 'main' }
  reply = { status: 'succeeded', final_text: JSON.stringify(fields) }
  expect(
    await generatePullRequestFields({
      context: {
        branch: 'topic',
        base: 'main',
        currentTitle: '',
        currentBody: '',
        currentDraft: false,
        commitSummary: 'fix startup',
        changeSummary: 'main.ts',
        patch: '+open()',
        branchChangedByPreparation: false
      },
      params: codex,
      target,
      spawnAgent
    })
  ).toMatchObject({ success: true, fields })
  expect(requests[1]).toMatchObject({
    adapter: 'codex',
    model: 'gpt-6-mini',
    reasoning_effort: 'low'
  })
  reply = { status: 'succeeded', result: 'Fix startup' }
  expect(
    await generateJiraIssueSummaryFromContext(
      { description: 'fails to start' },
      claude,
      target,
      spawnAgent
    )
  ).toMatchObject({ success: true, summary: 'Fix startup' })
  expect(
    await generateBranchName({
      context: { firstPrompt: 'Fix startup' },
      params: codex,
      target,
      spawnAgent
    })
  ).toMatchObject({ success: true, slug: 'fix-startup' })
  for (const body of requests) {
    expect(body).not.toHaveProperty('repo')
    expect(body).not.toHaveProperty('cwd')
    expect(body).not.toHaveProperty('push')
  }
})

it('reports sign-in and service failures without launching locally', async () => {
  vi.mocked(loadRoanKey).mockResolvedValueOnce({ key: null, source: 'none' })
  expect(await run()).toMatchObject({ success: false, error: 'Sign in to ROAN OS first' })
  expect(requests).toHaveLength(0)
  reply = { status: 'failed', result: { error_msg: 'The worker is offline' } }
  expect(await run()).toMatchObject({ success: false, error: 'The worker is offline' })
})

it.each(['cancel', 'timeout'])(
  'keeps the original lane and cancels the submitted task on %s',
  async (reason) => {
    vi.useFakeTimers()
    reply = { status: 'running' }
    const started = Promise.withResolvers<void>()
    accepted = started.resolve
    const result = run()
    await started.promise
    cancelLocalGeneration('commit-message', target.cwd, 'other-run')
    expect(cancellations).toHaveLength(0)
    if (reason === 'cancel') {
      cancelLocalGeneration('commit-message', target.cwd, target.laneId)
      expect(await result).toMatchObject({ success: false, canceled: true })
    } else {
      await vi.advanceTimersByTimeAsync(60_000)
      expect(await result).toMatchObject({ success: false, errorCode: 'timedOut' })
    }
    expect(cancellations).toEqual(['/v1/tasks/task-1/cancel'])
  }
)

it('keeps forwarded execution and explicit admin launches guarded', async () => {
  for (const method of [
    'git.generateCommitMessage',
    'git.generatePullRequestFields',
    'jira.generateIssueSummary'
  ]) {
    expect(guardRoanRpc(method, {})).toBeUndefined()
    await expect(guardRoanRpc(method, {}, true)).rejects.toThrow('denied')
  }
  changeNativeExecution(
    {
      configured: true,
      me: { role: 'admin' },
      source: 'env',
      keyPrefix: null,
      baseUrl: 'https://scheduler.example.invalid'
    },
    true
  )
  await expect(guardRoanRpc('git.generateCommitMessage', {})).rejects.toThrow('denied')
  expect(await run()).toMatchObject({ success: false })
  expect(requests).toHaveLength(0)
})
