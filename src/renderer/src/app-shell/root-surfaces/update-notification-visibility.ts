import type { UpdateStatus } from '../../../../shared/updater/update-status-types'

export function shouldMountUpdateCardForStatus(status: UpdateStatus): boolean {
  // ROAN: 检查中/无更新/检查失败都不弹卡片，只在设置页「关于」里用灰字显示状态；有新版本才提示。
  if (status.state === 'idle' || status.state === 'checking' || status.state === 'not-available') {
    return false
  }
  return true
}
