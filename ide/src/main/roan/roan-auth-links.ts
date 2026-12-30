import { translateMain } from '../i18n/main-translate'
import { resetNativeExecution } from './roan-execution-session'
import { app } from 'electron'
import { roanBaseUrl } from './roan-client'
import { writeRoanSettings } from './roan-settings'
import { broadcastAuth, verifyRoanIdentity } from './roan-auth-status'
import { startRoanWebAuth, processCallback, failWebAuth } from './roan-auth-flow'
import { loadRoanKey } from './roan-keychain'
import {
  isRoanLoginDeepLinkUrl,
  isRoanSchemeUrl,
  isTrustedLoginServer,
  parseRoanLoginServer,
  sameServerOrigin
} from './roan-login-link'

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

export type RoanLoginLinkOutcome =
  /** 没带 server、server 无效或不在白名单：只聚焦窗口。 */
  | 'focus'
  /** 已登录该服务器：只聚焦。 */
  | 'already-connected'
  /** 已有该服务器的有效凭据但当前不在用：切过去并聚焦。 */
  | 'switched'
  /** 未登录该服务器：已填入地址并开始网页授权。 */
  | 'started'
  /** 网页授权没能开始（原因已广播给界面）。 */
  | 'failed'

/**
 * 处理 roan://login?server=<地址>。
 * server 须为 https，主机为 roan.example.com / *.roan.example.com 或 IDE 已保存过的服务器，否则忽略 server、只聚焦。
 * 未登录该服务器时开始网页授权（授权成功后才切换服务器）；已登录时切到它。
 */
export async function handleRoanLoginDeepLink(raw: string): Promise<RoanLoginLinkOutcome> {
  const server = parseRoanLoginServer(raw)
  if (!server) {
    return 'focus'
  }
  const current = roanBaseUrl()
  // 环境变量固定了调度中心（开发/验收）时，深链不能把 IDE 指向别处。
  if (process.env.ROAN_SCHEDULER_URL && !sameServerOrigin(current, server)) {
    return 'focus'
  }
  const loaded = await loadRoanKey(server)
  const savedServers = loaded.key ? [current, server] : [current]
  if (!isTrustedLoginServer(server, savedServers)) {
    return 'focus'
  }
  if (loaded.key) {
    const status = await verifyRoanIdentity(server, loaded)
    if (status.me) {
      if (sameServerOrigin(current, server)) {
        return 'already-connected'
      }
      resetNativeExecution()
      writeRoanSettings({ baseUrl: server, lastProject: undefined })
      broadcastAuth(status)
      return 'switched'
    }
  }
  const result = await startRoanWebAuth(server)
  if (!result.ok) {
    if (result.errorCode !== 'AUTH_CANCELLED') {
      failWebAuth(
        result.errorCode ?? 'WEB_AUTH_FAILED',
        result.errorMsg ??
          translateMain('roan.cantStartBrowserAuthorization', 'Can’t start browser authorization')
      )
    }
    return 'failed'
  }
  return 'started'
}

/** 冷启动时 open-url / argv 可能早于 ready：等 app ready 后再读写设置并打开浏览器。 */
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
    // 先聚焦再开始授权，系统浏览器随后弹到前面。冷启动时主窗口照常打开。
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
