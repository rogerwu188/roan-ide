// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { applyRoanAuthStatus } from '@/components/roan/roan-auth-state'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { launchAgentInNewTabWithOutcome } from './launch-agent-in-new-tab'
import { nonRefusedAgentLaunch } from './agent-tab-launch-outcome.test-fixture'
import { runQuickCommandInNewTab } from '@/lib/terminal/quick-commands/run-quick-command-in-new-tab'
import { launchAgentTabShortcut } from '@/components/terminal/keyboard-shortcuts/agent-tab-shortcut-launch'
import { explainCommitWithDefaultAgent } from '@/components/right-sidebar/source-control/sync/explain-commit-with-agent'
import { launchOnboardingCompletionAgent } from '@/components/onboarding/onboarding-completion-agent-launch'
import { launchEnvironmentSetupAgent } from '../environment-setup-agent-launch'
import { launchSessionForkInWindow } from '@/components/terminal-pane/session-fork/terminal-agent-session-fork-launch'
import type { AgentSessionLaunchRequest } from '../routing/agent-session-launch-plan'

const { started } = vi.hoisted(() => ({ started: vi.fn() }))
vi.mock('@/store/index', () => ({
  useAppStore: {
    getState: () => ({
      activeGroupIdByWorktree: { tree: 'pane' },
      activeWorktreeId: 'tree',
      allWorktrees: () => [{ id: 'tree', repoId: 'project' }]
    })
  }
}))
vi.mock('@/lib/workspace/activation/worktree-activation', () => ({
  activateAndRevealWorktree: () => ({ primaryTabId: null }),
  activateAndRevealWorkspaceWithOutcome: () => ({ opened: { primaryTabId: null } }),
  activateAndRevealWorktreeWithOutcome: () => ({ opened: { primaryTabId: null } })
}))
vi.mock('../shortcuts/agent-tab-shortcuts', () => ({
  resolveDefaultAgentForWorktreeNewTab: async () => 'codex',
  resolveDefaultAgentForWorktree: async () => 'codex'
}))
vi.mock('../inventory/agent-detection-target-inventory', () => ({
  getDetectionTargetIdentityForWorktree: () => 'local'
}))
vi.mock('../routing/agent-session-launch-plan', () => ({
  awaitStructuredRouteHostAnswer: () => null,
  planAgentSessionLaunch: (_store: unknown, request: AgentSessionLaunchRequest) => ({
    ...request,
    route: 'structured-native-chat'
  })
}))
vi.mock('@/lib/agent-session/structured-agent-session-provisional-tab', () => ({
  beginStructuredAgentSessionProvisionalLaunch: (input: unknown) => {
    started(input)
    return {
      tab: { id: 'new-chat' },
      settlement: Promise.resolve({ kind: 'structured', sessionId: 'session' }),
      promptDeliveryResult: Promise.resolve({ delivered: true, failureNotified: false })
    }
  }
}))

const member = {
  configured: true,
  source: 'keychain' as const,
  keyPrefix: null,
  baseUrl: 'https://team.invalid',
  me: { role: 'member', name: 'Lin', live_v1: true }
}
const args = { agent: 'codex' as const, worktreeId: 'tree', groupId: 'pane', requestId: 'request' }

beforeEach(() => {
  vi.stubGlobal('window', Object.assign(window, { api: { roan: {} } }))
  applyRoanAuthStatus(member)
  roanUi.resetAccount()
  started.mockClear()
})
afterEach(() => {
  expect(getRoanUiState()).toMatchObject({ panelOpen: false, poolEntry: null })
  roanUi.closeLogin()
  applyRoanAuthStatus(null)
  vi.unstubAllGlobals()
})

it('opens the selected chat in the original split and passes through the first message', () => {
  const result = launchAgentInNewTabWithOutcome({
    ...args,
    requestedSurface: 'chat',
    prompt: 'Review'
  })
  expect(result).toMatchObject({ surface: { kind: 'local-chat', tabId: 'new-chat' } })
  expect(started).toHaveBeenCalledWith(
    expect.objectContaining({
      targetGroupId: 'pane',
      target: { worktreeId: 'tree' },
      plan: expect.objectContaining({ prompt: 'Review' })
    })
  )
})
it('uses the normal shortcut route even when the default resolves asynchronously', async () => {
  launchAgentTabShortcut(
    'tree',
    { agent: null, pendingAgent: Promise.resolve('codex') },
    () => true
  )
  await Promise.resolve()
  expect(started).toHaveBeenCalledTimes(1)
})
it('uses the quick command prompt', () => {
  runQuickCommandInNewTab({
    worktreeId: 'tree',
    command: {
      id: 'review',
      label: 'Review',
      action: 'agent-prompt',
      agent: 'codex',
      prompt: 'Review this diff'
    }
  })
  expect(started.mock.calls[0][0].plan.prompt).toBe('Review this diff')
})
it('keeps the commit reference in the explanation', async () => {
  await explainCommitWithDefaultAgent('tree', {
    id: 'abc123',
    displayId: 'abc123',
    subject: 'Demo',
    message: 'Demo',
    parentIds: []
  })
  expect(started.mock.calls[0][0].plan.prompt).toContain('git show --no-ext-diff abc123')
})
it('retains fork context as a draft', async () => {
  const result = launchSessionForkInWindow({ ...args, prompt: 'Earlier work', activate: true })
  await expect(result.completion).resolves.toBe(true)
  expect(started.mock.calls[0][0].plan).toMatchObject({
    prompt: 'Earlier work',
    promptDelivery: 'draft'
  })
})
it('opens the project environment helper', async () => {
  await expect(launchEnvironmentSetupAgent({ repoId: 'project' })).resolves.toBe(true)
  expect(started.mock.calls[0][0].target.worktreeId).toBe('tree')
})
it('opens the chosen agent after onboarding', async () => {
  await launchOnboardingCompletionAgent('tree', 'codex')
  expect(started.mock.calls[0][0].plan.agent).toBe('codex')
})
it.each([
  'diff_notes_send',
  'notes_send',
  'source_control_recovery',
  'conflict_resolution',
  'task_page',
  'new_workspace_composer',
  'native_chat',
  'sidebar'
] as const)('preserves delivery and workspace for %s', async (launchSource) => {
  const launched = nonRefusedAgentLaunch(
    launchAgentInNewTabWithOutcome({
      ...args,
      launchSource,
      prompt: 'Example context',
      promptDelivery: 'draft'
    })
  )
  await expect(launched?.promptDeliveryResult).resolves.toMatchObject({ delivered: true })
  expect(started.mock.calls[0][0].plan).toMatchObject({
    prompt: 'Example context',
    promptDelivery: 'draft'
  })
})
it('keeps background launches in their workspace', () => {
  expect(
    launchAgentInNewTabWithOutcome({ ...args, pendingActivationSpawn: true, activate: false })
  ).toMatchObject({
    surface: { kind: 'local-chat' }
  })
})
it('keeps a launch pending across sign-in and resolves delivery just once', async () => {
  applyRoanAuthStatus(null)
  const launched = nonRefusedAgentLaunch(
    launchAgentInNewTabWithOutcome({ ...args, prompt: 'First draft' })
  )
  expect(getRoanUiState().loginOpen).toBe(true)
  expect(started).not.toHaveBeenCalled()
  applyRoanAuthStatus(member)
  roanUi.closeLogin(true)
  applyRoanAuthStatus(member)
  await expect(launched?.promptDeliveryResult).resolves.toMatchObject({ delivered: true })
  expect(started).toHaveBeenCalledTimes(1)
  expect(started.mock.calls[0][0].plan.prompt).toBe('First draft')
})
it('retires a cancelled prompt before a later login', async () => {
  applyRoanAuthStatus(null)
  const launched = nonRefusedAgentLaunch(
    launchAgentInNewTabWithOutcome({ ...args, prompt: 'Private' })
  )
  roanUi.closeLogin()
  await expect(launched?.promptDeliveryResult).resolves.toMatchObject({ delivered: false })
  expect(started).not.toHaveBeenCalled()
})
