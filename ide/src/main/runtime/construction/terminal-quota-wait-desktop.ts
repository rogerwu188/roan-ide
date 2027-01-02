import { NATIVE_CHAT_USAGE_LIMIT_CONTINUE_MESSAGE } from '../../../shared/native-chat/transcript/continuation/native-chat-usage-limit-cut'
import { TerminalQuotaWait } from '../terminal/recovery/terminal-quota-wait'
import { RoanRuntimeWithTerminalWorkerRestartResume } from './roan-runtime-terminal-worker-restart-resume'
import type { AgentTransitionDetector } from '../../agent-hooks/observations/agent-transition-detector'
import { isOwnerFiled } from '../terminal/records/pty-audience'

import { TerminalUsageLimit } from '../terminal/recovery/terminal-usage-limit'
import { HEADLESS_RUNTIME_WINDOW_ID } from '../../../shared/remote-runtime/session-graph/runtime-session-contracts'
export abstract class RuntimeWithTerminalQuotaWait extends RoanRuntimeWithTerminalWorkerRestartResume {
  abstract readonly agentTransitions: AgentTransitionDetector
  protected readonly terminalUsageLimit = new TerminalUsageLimit({
    isSwitchingEnabled: () => this.store?.getSettings().automaticAccountSwitching === true,
    adapters: () => this.getAutomaticSwitchRuntime().adapters,
    paneMover: () => this.getAutomaticSwitchRuntime().paneMover,
    hostLaunchHome: (provider) => this.resolveStructuredAgentAccountHome(provider, 'read'),
    readHookRow: (paneKey) => this.agentTransitions.latestRow(paneKey),
    phaseOf: (paneKey) => this.agentTransitions.phaseOf(paneKey),
    readCooldowns: (provider) => this.getAutomaticSwitchRuntime().readCooldowns(provider),
    now: Date.now
  })
  protected readonly cliQuotaWait = new TerminalQuotaWait({
    read: (key) => this.agentTransitions.latestRow(key),
    target: (key, row) => {
      if (
        !process.versions.electron ||
        this.authoritativeWindowId === HEADLESS_RUNTIME_WINDOW_ID ||
        !this.store?.getSettings().terminalResumeAfterQuota ||
        this.getAgentStatusOrchestrationContextForPaneKey(key)
      ) {
        return null
      }
      const pty = this.getPtyRecordForPaneKey(key)
      if (
        !pty?.connected ||
        pty.connectionId ||
        pty.launchConfig ||
        pty.launchAgent ||
        pty.launchCommandAgent ||
        pty.agentSessionOwners.length ||
        !isOwnerFiled(pty.worktreeId) ||
        pty.foregroundAgent !== row.agentType ||
        !this.terminalRunFacts.readLastTypedInputAt(pty.ptyId)
      ) {
        return null
      }
      const handle = this.getTerminalHandleForPaneKey(key)
      const processIncarnation = handle && this.getTerminalProcessIncarnation(handle)
      return handle && processIncarnation
        ? {
            handle,
            ptyId: pty.ptyId,
            processIncarnation,
            inputRevision: this.terminalRunFacts.readTypedInputRevision(pty.ptyId)
          }
        : null
    },
    exited: (id, run) => this.subscribeToPtyExit(id, run),
    resume: (target, valid) =>
      this.sendTerminalAgentPrompt(target.handle, NATIVE_CHAT_USAGE_LIMIT_CONTINUE_MESSAGE, {
        inputKind: 'orchestration',
        expectedBinding: target,
        withholdSubmitOnDialog: true,
        onPermission: 'refuse',
        acceptQueued: true,
        beforeWrite: (id) => {
          if (id !== target.ptyId || !valid()) {
            throw new Error('terminal_handle_stale')
          }
        }
      })
  })
}
