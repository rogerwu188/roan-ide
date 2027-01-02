import type { AgentPaneChange } from '../../../agent-hooks/observations/agent-transition-detector'
import type { AgentStatusIpcPayload } from '../../../../shared/agent-status/contracts/agent-status-ipc-payload'
import { usageLimitResetsAt } from '../../../../shared/agent-session/failures/agent-session-usage-limit'
import {
  detectAntigravityTerminalUsageLimit,
  detectClaudeTerminalUsageLimit,
  detectCodexTerminalUsageLimit
} from './terminal-usage-limit-detect'

export type CliTarget = {
  ptyId: string
  processIncarnation: string
  handle: string
  inputRevision: number
}
type WaitDeps = {
  read: (key: string) => AgentStatusIpcPayload | null
  target: (key: string, row: AgentStatusIpcPayload) => CliTarget | null
  exited: (id: string, cancel: () => void) => () => void
  resume: (target: CliTarget, valid: () => boolean) => Promise<unknown>
}

function resetTime(row: AgentStatusIpcPayload, now: number) {
  if (
    row.structuredHost ||
    row.providerSessionOnly ||
    row.paneSleep ||
    row.isReplay ||
    row.connectionId ||
    row.executionHost === 'shared' ||
    row.orchestration ||
    row.launchConfig ||
    row.restoredUnconfirmed ||
    !row.providerSession?.id ||
    row.turnEndDisposition === 'ambiguous' ||
    row.mainAgent?.outcome !== 'failure'
  ) {
    return
  }
  const limit =
    row.agentType === 'claude'
      ? detectClaudeTerminalUsageLimit(row, now)
      : row.agentType === 'codex'
        ? detectCodexTerminalUsageLimit(row, now)
        : row.agentType === 'antigravity'
          ? detectAntigravityTerminalUsageLimit(row, now)
          : null
  return limit && !limit.cause ? usageLimitResetsAt(limit.resetsAt, now) : undefined
}

/** Only a fresh failure can arm a wait. A replay or a sibling's cooldown cannot. */
export class TerminalQuotaWait {
  private readonly pending = new Map<string, () => void>()
  constructor(private readonly deps: WaitDeps) {}
  clear() {
    for (const cancel of this.pending.values()) {
      cancel()
    }
  }
  observe(change: AgentPaneChange) {
    const key = change.paneKey
    if (change.kind === 'observed') {
      return
    }
    this.pending.get(key)?.()
    if (
      change.kind !== 'moved' ||
      change.workspace?.sshHostId ||
      change.from !== 'working' ||
      (change.to !== 'done' && change.to !== 'rest')
    ) {
      return
    }
    const row = this.deps.read(key)
    if (!row) {
      return
    }
    const now = Date.now()
    const reset = resetTime(row, now)
    if (!reset || reset <= now) {
      return
    }
    const target = this.deps.target(key, row)
    if (!target) {
      return
    }
    const valid = () => {
      const next = this.deps.read(key)
      if (
        !next ||
        next.stateStartedAt !== row.stateStartedAt ||
        next.agentType !== row.agentType ||
        next.providerSession?.id !== row.providerSession?.id ||
        next.executionId !== row.executionId ||
        resetTime(next, now) !== reset
      ) {
        return false
      }
      const live = this.deps.target(key, next)
      return (
        !!live &&
        live.handle === target.handle &&
        live.ptyId === target.ptyId &&
        live.processIncarnation === target.processIncarnation &&
        live.inputRevision === target.inputRevision
      )
    }
    let timer: ReturnType<typeof setTimeout> | undefined
    let cancelled = false
    const cancel = () => {
      cancelled = true
      clearTimeout(timer)
      this.pending.delete(key)
      detach()
    }
    const detach = this.deps.exited(target.ptyId, cancel)
    this.pending.set(key, cancel)
    const check = () => {
      if (cancelled) {
        return
      }
      if (!valid()) {
        cancel()
        return
      }
      const left = reset - Date.now()
      if (left > 0) {
        timer = setTimeout(check, Math.min(left, 60_000))
        timer.unref?.()
        return
      }
      void this.deps
        .resume(target, () => !cancelled && valid())
        .catch(() => undefined)
        .finally(() => {
          if (!cancelled) {
            cancel()
          }
        })
    }
    check()
  }
}
