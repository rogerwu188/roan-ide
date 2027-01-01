import type { QuotaSnapshot } from './member-quota'
import type { PoolChatSupport } from './pool-selection'

export type RoanMe = {
  live_v1?: boolean
  task_v1?: boolean
  name?: string
  role?: string
  via?: string
  role_label?: string
  role_label_en?: string
  email?: string
  [key: string]: unknown
}

export type ChatSite = { owner: string; name: string }
export type RoanAccount = { owner: string; baseUrl: string; email: string; siteName?: string }

export type RoanAuthStatus = {
  siteName?: string
  accounts?: RoanAccount[]
  localExecutionEnabled?: boolean
  roanPoolClaudeEnabled?: boolean
  roanPoolCodexEnabled?: boolean
  configured: boolean
  source: 'keychain' | 'env' | 'none'
  keyPrefix: string | null
  baseUrl: string
  me: RoanMe | null
  reviewOwner?: string
  /** Only for resuming a pending sign-in. Null means this installation has no prior site. */
  resumeOwner?: string | null
  errorCode?: string
  errorMsg?: string
}

export type RoanSettings = {
  roanPoolClaudeEnabled?: boolean
  roanPoolCodexEnabled?: boolean
  baseUrl: string
  /** 仅对当前已验证的管理员会话生效。 */
  localExecutionEnabled: boolean
  pluginMarketplaceEnabled: boolean
  autoUpdateEnabled: boolean
  /** 用户自己拨过「自动更新」开关；没拨过时按默认（打开）。 */
  autoUpdateChosen?: boolean
  /** 上次选用的项目键（name），用于新建任务默认选中。 */
  lastProject?: string
  /** 上次派单选用的模型；空表示「自动（按机器默认）」。 */
  lastModel?: string
}

export type RoanActionResult = {
  ok: boolean
  errorCode?: string
  errorMsg?: string
  [key: string]: unknown
}

export type RoanWebAuthResult = {
  ok: boolean
  errorCode?: string
  errorMsg?: string
  auth?: RoanAuthStatus
}

export type RoanWebAuthStarted = {
  /** 本次授权使用的调度中心地址。 */
  baseUrl: string
  mode: 'app' | 'loopback'
  /** 在系统浏览器打开的 /admin/connect/ide 授权地址。 */
  url: string
  expiresIn: number
}

export type RoanWebAuthStartResult = {
  /** 在系统浏览器打开的 /connect/ide 授权地址。 */
  url?: string
  /** 本机回环回调地址（127.0.0.1:<随机端口>/callback）。 */
  loopbackUrl?: string
  mode?: 'app' | 'loopback'
  expiresIn?: number
} & RoanActionResult

export type RoanSite = { url: string; name: string }
export type RoanSiteLookup =
  | { kind: 'found'; sites: RoanSite[]; preferred?: string }
  | { kind: 'invalid' | 'limited' | 'manual' }

export type LiveWait = { id: string; reason: string }

export type RoanAuthApi = {
  chatSite(sessionId: string, providerId?: string): Promise<ChatSite | null>
  onChatSite(listener: (sessionId: string, site: ChatSite) => void): () => void
  consumeLoginSite(): Promise<string | null>
  onLoginSuggested(listener: () => void): () => void
  switchAccount(owner: string): Promise<RoanActionResult>
  findSites(email: string): Promise<RoanSiteLookup>
  watchLiveWait(sessionId: string, listener: (wait: LiveWait | null) => void): () => void
  stopLiveWait(sessionId: string, id: string): Promise<void>
  getAuthStatus(): Promise<RoanAuthStatus>
  getMemberQuota(owner: string, afterTurn?: boolean): Promise<QuotaSnapshot | null>
  getPoolChatSupport(): Promise<PoolChatSupport>
  logout(): Promise<RoanActionResult>
  /** 网页授权：打开调度中心 /connect/ide，监听 roan://auth 与本机回环回调。 */
  startWebAuth(
    baseUrl?: string,
    options?: { loopback?: boolean; email?: string }
  ): Promise<RoanWebAuthStartResult>
  cancelWebAuth(): Promise<RoanActionResult>
  consumeWebAuthResult(): Promise<RoanWebAuthResult | null>
  onWebAuthResult(listener: (result: RoanWebAuthResult) => void): () => void
  /** 网页授权已开始（界面按钮或 roan://login 深链触发）。 */
  onWebAuthStarted(listener: (started: RoanWebAuthStarted) => void): () => void
  getSettings(): Promise<RoanSettings>
  updateSettings(patch: Partial<RoanSettings>): Promise<RoanSettings>
  onAuthChanged(listener: (status: RoanAuthStatus) => void): () => void
}
