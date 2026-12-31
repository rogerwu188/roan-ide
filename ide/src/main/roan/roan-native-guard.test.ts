import { expect, it } from 'vitest'
import { guardRoanRpc, installRoanNativeGuard } from './roan-native-guard'

it('checks native replays, forwarded session actions and IDE prompts without screening terminal input', async () => {
  const restore = installRoanNativeGuard(async () => {
    throw new Error('denied')
  })
  try {
    for (const forwarded of [false, true]) {
      for (const method of [
        'agent.launchReplay',
        'agentSession.ensure',
        'agentSession.send',
        'agentSession.restartResume',
        'agentSession.queuedMessagesResume',
        'orchestration.workerStart',
        'terminal.ensureAgentSession'
      ]) {
        await expect(guardRoanRpc(method, {}, forwarded)).rejects.toThrow('denied')
      }
      for (const intent of [
        { agentPrompt: true },
        { requireAgentStatus: 'sendable' },
        { resolvedLaunchDraft: { text: 'continue', createdAt: 1 } }
      ]) {
        await expect(guardRoanRpc('terminal.send', intent, forwarded)).rejects.toThrow('denied')
      }
      expect(guardRoanRpc('terminal.send', { text: 'claude\r' }, forwarded)).toBeUndefined()
      expect(guardRoanRpc('terminal.create', { command: 'echo codex' }, forwarded)).toBeUndefined()
      expect(guardRoanRpc('agentSession.history', {}, forwarded)).toBeUndefined()
      expect(guardRoanRpc('agentSession.cancel', {}, forwarded)).toBeUndefined()
    }
  } finally {
    restore()
  }
})

it('keeps IDE operations on the executor and manual terminal input outside it', async () => {
  const restore = installRoanNativeGuard(async (channel) => {
    if (channel === 'personal') {
      throw new Error('personal process')
    }
    return async () => {}
  })
  try {
    const methods = [
      'agent.launch',
      'agent.launchReplay',
      'agent.send',
      'orchestration.run',
      'orchestration.dispatch',
      'orchestration.workerStart',
      'orchestration.send',
      'orchestration.ask',
      'bots.groups.send',
      'bots.suggestions.start',
      'bots.session.start',
      'bots.kickoff.retry',
      'bots.sendRunAgain',
      'automation.runNow',
      'terminal.createAgentSession',
      'terminal.ensureAgentSession',
      ...[
        'create',
        'ensure',
        'attach',
        'rewind',
        'setOption',
        'setTargetSelection',
        'mcpAppSetModelContext',
        'send',
        'conversationCommand',
        'queuedMessageSend',
        'queuedMessagesResume',
        'queuedMessagesSendAll',
        'continueInterrupted',
        'restartContinue',
        'restartResume',
        'resumeUsageLimitContinue',
        'threadGoal',
        'respondToApproval',
        'respondToQuestion',
        'approveAutoReviewDenial',
        'skipAsyncQuestions',
        'mcpAppCallTool',
        'regenerateName'
      ].map((action) => `agentSession.${action}`)
    ]
    for (const forwarded of [false, true]) {
      for (const method of methods) {
        await expect(guardRoanRpc(method, {}, forwarded)).resolves.toBeTypeOf('function')
      }
      for (const method of [
        'terminal.create',
        'terminal.split',
        'worktree.create',
        'session.tabs.createTerminal'
      ]) {
        await expect(guardRoanRpc(method, { agent: 'claude' }, forwarded)).resolves.toBeTypeOf(
          'function'
        )
        expect(guardRoanRpc(method, {}, forwarded)).toBeUndefined()
      }
      await expect(
        guardRoanRpc('terminal.send', { agentPrompt: true }, forwarded)
      ).resolves.toBeTypeOf('function')
      expect(guardRoanRpc('terminal.send', { text: 'codex' }, forwarded)).toBeUndefined()
    }
  } finally {
    restore()
  }
})

it('uses the desktop generator locally and protects remote personal generation', async () => {
  const restore = installRoanNativeGuard(
    async () => {
      throw new Error('personal')
    },
    () => async () => {
      throw new Error('generation not requested')
    }
  )
  try {
    for (const method of [
      'git.generateCommitMessage',
      'git.generatePullRequestFields',
      'jira.generateIssueSummary'
    ]) {
      expect(guardRoanRpc(method, {})).toBeUndefined()
      await expect(guardRoanRpc(method, {}, true)).rejects.toThrow('personal')
    }
  } finally {
    restore()
  }
})
