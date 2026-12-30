import type { UpdateCheckOptions } from '../../../../../shared/updater/update-status-types'

/** ROAN: 检查更新失败（断网/404/超时）一律静默，绝不弹错误框；状态在设置页「关于」里以灰字显示。 */
export function runUpdateCheck(options?: UpdateCheckOptions): void {
  void window.api.updater.check(options).catch(() => {})
}
