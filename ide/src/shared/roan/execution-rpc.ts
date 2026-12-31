import { isRoanAgentTerminalSend, isRoanAgentTerminalStart } from './terminal-execution'

const sessionActions = new Set([
  'agentSession.create',
  'agentSession.ensure',
  'agentSession.attach',
  'agentSession.rewind',
  'agentSession.setOption',
  'agentSession.setTargetSelection',
  'agentSession.mcpAppSetModelContext',
  'agentSession.send',
  'agentSession.conversationCommand',
  'agentSession.queuedMessageSend',
  'agentSession.queuedMessagesResume',
  'agentSession.queuedMessagesSendAll',
  'agentSession.continueInterrupted',
  'agentSession.restartContinue',
  'agentSession.restartResume',
  'agentSession.resumeUsageLimitContinue',
  'agentSession.threadGoal',
  'agentSession.respondToApproval',
  'agentSession.respondToQuestion',
  'agentSession.approveAutoReviewDenial',
  'agentSession.skipAsyncQuestions',
  'agentSession.mcpAppCallTool',
  'agentSession.regenerateName'
])

const executorActions = new Set([
  'agent.launch',
  'agent.launchReplay',
  'orchestration.run',
  'orchestration.dispatch',
  'orchestration.workerStart',
  'orchestration.send',
  'orchestration.ask',
  'bots.groups.send',
  'bots.suggestions.start',
  'agent.send',
  'terminal.createAgentSession',
  'terminal.ensureAgentSession',
  'bots.session.start',
  'bots.kickoff.retry',
  'bots.sendRunAgain',
  'automation.runNow'
])

const generationActions = new Set([
  'git.generateCommitMessage',
  'git.generatePullRequestFields',
  'jira.generateIssueSummary'
])

export function isGenerationAction(method: string): boolean {
  return generationActions.has(method)
}

export function roanExecutionChannel(method: string, params: unknown) {
  if (sessionActions.has(method)) {
    return 'session'
  }
  if (
    isGenerationAction(method) ||
    executorActions.has(method) ||
    (method === 'terminal.send' && isRoanAgentTerminalSend(params)) ||
    ([
      'terminal.create',
      'terminal.split',
      'worktree.create',
      'session.tabs.createTerminal'
    ].includes(method) &&
      isRoanAgentTerminalStart(params))
  ) {
    return 'executor'
  }
  return undefined
}
