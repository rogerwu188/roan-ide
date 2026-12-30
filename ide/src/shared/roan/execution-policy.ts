import type { RoanAuthStatus } from './types'

type Status = RoanAuthStatus | null | undefined

export function isRoanExecutionAdmin(status: Status): boolean {
  return status?.configured === true && !status.errorCode && status.me?.role === 'admin'
}

export function canRunRoanNative(status: Status): boolean {
  return isRoanExecutionAdmin(status) && status?.localExecutionEnabled === true
}
