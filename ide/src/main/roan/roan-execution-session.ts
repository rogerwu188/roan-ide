import { translateMain } from '../i18n/main-translate'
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

export function executionGeneration(): number {
  return generation
}

export function resetNativeExecution(): void {
  generation++
  active = undefined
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
  }
}

export function executionSettings(settings: RoanSettings = readRoanSettings()): RoanSettings {
  const enabled = !!activeExecution()
  return {
    ...settings,
    localExecutionEnabled: enabled,
    roanPoolClaudeEnabled: false,
    roanPoolCodexEnabled: false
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
  const { localExecutionEnabled, roanPoolClaudeEnabled, roanPoolCodexEnabled } = executionSettings()
  return { ...status, localExecutionEnabled, roanPoolClaudeEnabled, roanPoolCodexEnabled }
}
