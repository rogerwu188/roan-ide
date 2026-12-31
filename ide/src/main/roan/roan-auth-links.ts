import { app, BrowserWindow } from 'electron'
import { roanBaseUrl } from './roan-client'
import { processCallback } from './roan-auth-flow'
import { isRoanLoginDeepLinkUrl, isRoanSchemeUrl, parseRoanLoginServer } from './roan-login-link'

/** 是否为 roan://auth 回调地址（只认这个 host，不接受其它 roan:// 链接）。 */
export function isRoanAuthCallbackUrl(raw: string): boolean {
  if (typeof raw !== 'string' || !raw) {
    return false
  }
  try {
    const parsed = new URL(raw)
    return (
      parsed.protocol === 'roan:' &&
      parsed.hostname === 'auth' &&
      (parsed.pathname === '' || parsed.pathname === '/')
    )
  } catch {
    return false
  }
}

export async function handleRoanAuthCallbackUrl(raw: string): Promise<void> {
  if (!isRoanAuthCallbackUrl(raw)) {
    return
  }
  let parsed: URL
  try {
    parsed = new URL(raw)
  } catch {
    return
  }
  await processCallback({
    code: parsed.searchParams.get('code') ?? '',
    state: parsed.searchParams.get('state') ?? '',
    error: parsed.searchParams.get('error') ?? ''
  })
}

export function findRoanAuthUrlInArgv(argv: readonly string[]): string | null {
  for (const arg of argv) {
    if (typeof arg === 'string' && isRoanAuthCallbackUrl(arg)) {
      return arg
    }
  }
  return null
}

/** Windows/Linux second-instance argv 与冷启动 argv：命中 roan://auth 时返回 true（不触发窗口激活）。 */
export function handleRoanAuthArgv(argv: readonly string[]): boolean {
  const url = findRoanAuthUrlInArgv(argv)
  if (!url) {
    return false
  }
  void handleRoanAuthCallbackUrl(url)
  return true
}

export { isRoanLoginDeepLinkUrl, parseRoanLoginServer } from './roan-login-link'

export type RoanLoginLinkOutcome = 'focus' | 'confirm' | 'failed'

let loginSite: string | null = null

export function consumeLoginSite(): string | null {
  const server = loginSite
  loginSite = null
  return server
}

// A link can suggest an origin, never read a credential or start a network request.
export async function handleRoanLoginDeepLink(raw: string): Promise<RoanLoginLinkOutcome> {
  const server = parseRoanLoginServer(raw)
  if (!server || (process.env.ROAN_SCHEDULER_URL && roanBaseUrl() !== server)) {
    return 'focus'
  }
  loginSite = server
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) {
      win.webContents.send('roan:loginSuggested')
    }
  }
  return 'confirm'
}

export function runRoanLoginDeepLink(raw: string): Promise<RoanLoginLinkOutcome> {
  const run = (): Promise<RoanLoginLinkOutcome> =>
    handleRoanLoginDeepLink(raw).catch((error: unknown) => {
      console.warn('[roan] roan://login failed:', error instanceof Error ? error.message : error)
      return 'failed' as const
    })
  return app.isReady() ? run() : app.whenReady().then(run)
}

export function findRoanLoginUrlInArgv(argv: readonly string[]): string | null {
  for (const arg of argv) {
    if (typeof arg === 'string' && isRoanLoginDeepLinkUrl(arg)) {
      return arg
    }
  }
  return null
}

/** Windows/Linux second-instance argv 与冷启动 argv：命中 roan://login 时返回 true。 */
export function handleRoanLoginArgv(argv: readonly string[]): boolean {
  const url = findRoanLoginUrlInArgv(argv)
  if (!url) {
    return false
  }
  void runRoanLoginDeepLink(url)
  return true
}

/** 登录深链照常激活桌面（返回 false 交给调用方聚焦），授权回调只更新会话。 */
export function routeRoanAccountArgs(argv: readonly string[]): boolean {
  if (handleRoanAuthArgv(argv)) {
    return true
  }
  handleRoanLoginArgv(argv)
  return false
}

export function routeRoanAccountUrl(url: string, activate: () => void): boolean {
  if (isRoanAuthCallbackUrl(url)) {
    void handleRoanAuthCallbackUrl(url)
    return true
  }
  if (isRoanLoginDeepLinkUrl(url)) {
    if (app.isReady()) {
      activate()
    }
    void runRoanLoginDeepLink(url)
    return true
  }
  return false
}

/** macOS open-url 兜底：其它 roan:// 链接（未知 host）只把 IDE 带到前台，不报错；冷启动时窗口照常打开。 */
export function focusOtherRoanUrl(url: string, activate: () => void): boolean {
  if (!isRoanSchemeUrl(url)) {
    return false
  }
  if (app.isReady()) {
    activate()
  }
  return true
}
