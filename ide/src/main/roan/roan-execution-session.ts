import { translateMain } from '../i18n/main-translate'
import { setPoolChatOnly } from '../../shared/agent-launch/choices/structured-native-chat-launch-route'
import { isRoanExecutionAdmin } from '../../shared/roan/execution-policy'
import type { RoanAuthStatus, RoanSettings } from '../../shared/roan/types'
import { readRoanSettings } from './roan-settings'

export const nativeDisabledMessage = () =>
  translateMain(
    'roan.localAndSSHExecutionRequireAdminAccessAnd',
    'Local and SSH execution require admin access and must be enabled. Use the ROAN compute pool.'
  )

type ExecutionSession = {
  owner: string
  suspended?: boolean
  confirmed?: Promise<boolean>
}

let active: ExecutionSession | undefined
let generation = 0
let scope = new AbortController()

export function executionSignal(): AbortSignal {
  return scope.signal
}

export function executionGeneration(): number {
  return generation
}

export function resetNativeExecution(): void {
  generation++
  scope.abort()
  scope = new AbortController()
  active = undefined
  setPoolChatOnly(true)
}

function owner(status: RoanAuthStatus): string {
  return JSON.stringify([status.baseUrl, status.me?.email, status.me?.name])
}

export function activeExecution(): ExecutionSession | undefined {
  return active?.suspended ? undefined : active
}

export function changeNativeExecution(status: RoanAuthStatus, enabled: boolean): void {
  if (enabled && !isRoanExecutionAdmin(status)) {
    throw new Error(nativeDisabledMessage())
  }
  resetNativeExecution()
  if (enabled) {
    active = { owner: owner(status) }
    setPoolChatOnly(false)
  }
}

export function executionSettings(settings: RoanSettings = readRoanSettings()): RoanSettings {
  const enabled = !!activeExecution()
  return {
    ...settings,
    localExecutionEnabled: enabled,
    roanPoolClaudeEnabled: !enabled,
    roanPoolCodexEnabled: !enabled
  }
}

export function executionStatus(status: RoanAuthStatus): RoanAuthStatus {
  if (active) {
    // A transport outage disables execution until the same admin is verified again.
    if (status.errorCode === 'NETWORK_ERROR' || status.errorCode === 'SERVICE_UNAVAILABLE') {
      if (!active.suspended) {
        generation++
        active.suspended = true
      }
    } else if (!isRoanExecutionAdmin(status) || active.owner !== owner(status)) {
      resetNativeExecution()
    } else {
      active.suspended = false
    }
  }
  setPoolChatOnly(!activeExecution())
  const { localExecutionEnabled, roanPoolClaudeEnabled, roanPoolCodexEnabled } = executionSettings()
  return { ...status, localExecutionEnabled, roanPoolClaudeEnabled, roanPoolCodexEnabled }
}
