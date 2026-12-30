import {
  isRoanAgentTerminalStart,
  isRoanAgentTerminalSend
} from '../../shared/roan/terminal-execution'
import type { PoolProvider } from '../../shared/roan/pool-selection'

type Revalidate = () => Promise<void>
type Authorize = (channel?: PoolProvider | 'personal' | 'session') => Promise<Revalidate>

let authorize: Authorize | undefined

// Standalone Node hosts have no desktop identity. Their outgoing desktop RPC is guarded before forwarding.
export function installRoanNativeGuard(guard: Authorize): () => void {
  const previous = authorize
  authorize = guard
  return () => {
    authorize = previous
  }
}

export function guardRoanPersonalExecution() {
  return authorize?.('personal')
}

export function guardRoanTerminalStart(params: unknown) {
  return isRoanAgentTerminalStart(params) ? authorize?.('personal') : undefined
}

export function guardRoanAcquisition(
  agent: string,
  location?: { executionHostId: string; wslDistro: string | null }
) {
  const local = location?.executionHostId === 'local' && location.wslDistro === null
  return authorize?.(local && (agent === 'claude' || agent === 'codex') ? agent : 'personal')
}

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

const personalActions = new Set([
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
  'automation.runNow',
  'git.generateCommitMessage',
  'git.generatePullRequestFields',
  'jira.generateIssueSummary'
])

export function guardRoanRpc(method: string, params: unknown, forwarded = false) {
  if (sessionActions.has(method)) {
    // The local provider knows the actual channel at acquisition. Remote hosts use their own account.
    return authorize?.(forwarded ? 'personal' : 'session')
  }
  if (
    personalActions.has(method) ||
    (method === 'terminal.send' && isRoanAgentTerminalSend(params)) ||
    ([
      'terminal.create',
      'terminal.split',
      'worktree.create',
      'session.tabs.createTerminal'
    ].includes(method) &&
      isRoanAgentTerminalStart(params))
  ) {
    return authorize?.('personal')
  }
  return undefined
}
