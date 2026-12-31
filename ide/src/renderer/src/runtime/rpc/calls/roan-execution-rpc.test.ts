import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { callRuntimeRpc } from './runtime-rpc-call'

const member = {
  baseUrl: 'https://team.invalid',
  configured: true,
  source: 'keychain' as const,
  keyPrefix: null,
  me: { name: 'Sam', role: 'member', live_v1: true }
}
const target = { kind: 'local' } as const
const sent: unknown[] = []
beforeEach(() => {
  sent.length = 0
  vi.stubGlobal('window', {
    api: {
      roan: {},
      runtime: {
        call: async (request: unknown) => {
          sent.push(request)
          return { ok: true, result: 'received' }
        }
      }
    }
  })
  applyRoanAuthStatus(null)
  roanUi.resetAccount()
})
afterEach(() => {
  expect(getRoanUiState().panelOpen).toBe(false)
  expect(getRoanUiState().poolEntry).toBeNull()
  roanUi.closeLogin()
  applyRoanAuthStatus(null)
  vi.unstubAllGlobals()
})

it.each([
  'automation.runNow',
  'orchestration.run',
  'orchestration.dispatch',
  'orchestration.workerStart',
  'orchestration.send',
  'orchestration.ask',
  'bots.session.start',
  'bots.groups.send',
  'bots.suggestions.start',
  'bots.kickoff.retry',
  'bots.sendRunAgain',
  'agent.send',
  'agent.launch',
  'agent.launchReplay',
  'git.generatePullRequestFields',
  'jira.generateIssueSummary',
  'git.generateCommitMessage',
  'agentSession.send',
  'terminal.send',
  'worktree.create'
])('resumes %s once on the original host and keeps the payload', async (method) => {
  const params = { agent: 'codex', agentPrompt: true, text: 'Sample review', id: 'demo' }
  const request = callRuntimeRpc(target, method, params)
  expect(getRoanUiState().loginOpen).toBe(true)
  expect(sent).toEqual([])
  applyRoanAuthStatus(member)
  roanUi.closeLogin(true)
  await expect(request).resolves.toBe('received')
  expect(sent).toEqual([{ method, params }])
})
it('never forwards an action after cancelling or changing sites', async () => {
  const action = callRuntimeRpc(target, 'bots.session.start')
  roanUi.closeLogin()
  await expect(action).rejects.toMatchObject({ name: 'AbortError' })
  applyRoanAuthStatus({ ...member, configured: false, me: null })
  const retry = callRuntimeRpc(target, 'orchestration.ask')
  applyRoanAuthStatus({ ...member, baseUrl: 'https://other.invalid' })
  roanUi.closeLogin(true)
  await expect(retry).rejects.toMatchObject({ name: 'AbortError' })
  expect(sent).toEqual([])
})
it('allows discovery on first use but never resumes an expired login as another member', async () => {
  applyRoanAuthStatus({
    ...member,
    baseUrl: 'https://default.invalid',
    configured: false,
    me: null,
    source: 'none',
    resumeOwner: null
  })
  const first = callRuntimeRpc(target, 'agent.send')
  applyRoanAuthStatus({ ...member, reviewOwner: 'member-a' })
  roanUi.closeLogin(true)
  await expect(first).resolves.toBe('received')

  applyRoanAuthStatus({ ...member, me: null, resumeOwner: 'member-a' })
  const retry = callRuntimeRpc(target, 'agent.send')
  applyRoanAuthStatus({ ...member, reviewOwner: 'member-b' })
  roanUi.closeLogin(true)
  await expect(retry).rejects.toMatchObject({ name: 'AbortError' })
  expect(sent).toHaveLength(1)
})
it('does not prompt for regular shell input, viewing history or stopping work', async () => {
  for (const method of [
    'terminal.send',
    'agentSession.history',
    'agentSession.cancel',
    'automation.runs'
  ]) {
    await expect(callRuntimeRpc(target, method, { text: 'codex' })).resolves.toBe('received')
  }
  expect(getRoanUiState().loginOpen).toBe(false)
})
