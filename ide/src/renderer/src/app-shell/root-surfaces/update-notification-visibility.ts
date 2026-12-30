import type { UpdateStatus } from '../../../../shared/updater/update-status-types'

export function shouldMountUpdateCardForStatus(status: UpdateStatus): boolean {
  if (status.state === 'idle') {
    return false
  }
  // ROAN: 自动检查时，检查中/无更新/检查失败都不打扰；用户自己点了「检查更新」，每一种结果都要有回应。
  if (status.state === 'checking' || status.state === 'not-available') {
    return Boolean(status.userInitiated)
  }
  return true
}
