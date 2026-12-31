import type { RoanAuthStatus } from './types'

type Status = RoanAuthStatus | null | undefined

// A signed-out user can open a local chat and draft a message. Sending still needs a verified user.
export function isPoolChat(
  agent: string,
  hostId: string | null | undefined,
  status: Status
): boolean {
  return (
    hostId === 'local' && (agent === 'claude' || agent === 'codex') && !canRunRoanNative(status)
  )
}

export function isRoanExecutionAdmin(status: Status): boolean {
  return status?.configured === true && !status.errorCode && status.me?.role === 'admin'
}

export function canRunRoanNative(status: Status): boolean {
  return isRoanExecutionAdmin(status) && status?.localExecutionEnabled === true
}

export function canUsePoolExecutor(status: Status): boolean {
  return (
    status?.configured === true &&
    !status.errorCode &&
    (status.me?.live_v1 === true || status.me?.task_v1 === true)
  )
}

export function canLaunchRoanAgent(status: Status): boolean {
  return canUsePoolExecutor(status) || canRunRoanNative(status)
}

export function shouldUseTaskPoolChat(status: Status): boolean {
  return canUsePoolExecutor(status) && !canRunRoanNative(status) && status?.me?.live_v1 !== true
}
