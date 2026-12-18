import { app, shell } from 'electron'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { randomBytes } from 'node:crypto'
import { readFileSync, unlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import type {
  RoanActionResult,
  RoanLoginResult,
  RoanWebAuthResult,
  RoanWebAuthStartResult
} from '../../shared/roan/types'
import { exchangeConnectCode, roanBaseUrl, type RoanResponse } from './roan-client'
import { saveRoanKey } from './roan-keychain'
import { normalizeRoanBaseUrl, writeRoanSettings } from './roan-settings'
import { broadcastAuth, broadcastWebAuthResult, getRoanAuthStatus } from './roan-auth-status'

/** STD-85 网页授权：内存中的一次性 state（5 分钟）+ 127.0.0.1 回环监听（2 分钟）+ roan://auth 回调。 */

const STATE_TTL_MS = 5 * 60 * 1000
const LOOPBACK_TTL_MS = 2 * 60 * 1000
const APP_REDIRECT = 'roan://auth'
const LOOPBACK_PATH = '/callback'
const PENDING_FILE = 'roan-web-auth-pending.json'
const STATE_RE = /^[A-Za-z0-9._~-]{8,256}$/

interface PendingAuth {
  state: string
  baseUrl: string
  expiresAt: number
  loopbackUrl: string
  server: Server | null
  loopbackClosed: boolean
  loopbackTimer: NodeJS.Timeout | null
  expiryTimer: NodeJS.Timeout | null
  completing: boolean
}

interface PersistedPending {
  state: string
  baseUrl: string
  expiresAt: number
}

interface CallbackParams {
  code: string
  state: string
  error: string
}

export interface WebAuthOutcome {
  ok: boolean
  title: string
  message: string
  errorCode?: string
}

let pending: PendingAuth | null = null
let lastResult: RoanWebAuthResult | null = null
let lastSuccessAt = 0
const handledCodes = new Set<string>()

function pendingFilePath(): string {
  return join(app.getPath('userData'), PENDING_FILE)
}

function newState(): string {
  return randomBytes(24).toString('base64url')
}

function persistPending(session: PendingAuth): void {
  try {
    writeFileSync(
      pendingFilePath(),
      `${JSON.stringify({ state: session.state, baseUrl: session.baseUrl, expiresAt: session.expiresAt })}\n`,
      { mode: 0o600 }
    )
  } catch {
    // 冷启动恢复是增强项：写入失败不影响本次运行中的回调。
  }
}

function clearPersistedPending(): void {
  try {
    unlinkSync(pendingFilePath())
  } catch {
    // 不存在时忽略。
  }
}

function readPersistedPending(): PersistedPending | null {
  try {
    const raw = JSON.parse(readFileSync(pendingFilePath(), 'utf8')) as Partial<PersistedPending>
    if (
      typeof raw.state === 'string' &&
      STATE_RE.test(raw.state) &&
      typeof raw.baseUrl === 'string' &&
      typeof raw.expiresAt === 'number'
    ) {
      return { state: raw.state, baseUrl: raw.baseUrl, expiresAt: raw.expiresAt }
    }
  } catch {
    // 损坏或不存在都当作没有待处理会话。
  }
  return null
}

function closeLoopback(session: PendingAuth): void {
  session.loopbackClosed = true
  if (session.loopbackTimer) {
    clearTimeout(session.loopbackTimer)
    session.loopbackTimer = null
  }
  if (session.server) {
    const server = session.server
    session.server = null
    try {
      server.close()
    } catch {
      // 已关闭时忽略。
    }
  }
}

function clearPending(): void {
  const session = pending
  pending = null
  if (session) {
    if (session.expiryTimer) {
      clearTimeout(session.expiryTimer)
      session.expiryTimer = null
    }
    closeLoopback(session)
  }
  clearPersistedPending()
}

function rememberResult(result: RoanWebAuthResult, broadcast = true): void {
  lastResult = result
  if (broadcast) {
    broadcastWebAuthResult(result)
  }
}

function fail(code: string, message: string): WebAuthOutcome {
  rememberResult({ ok: false, errorCode: code, errorMsg: message })
  return { ok: false, title: '授权未完成', message, errorCode: code }
}

export function consumeRoanWebAuthResult(): RoanWebAuthResult | null {
  const result = lastResult
  lastResult = null
  return result
}

function mapExchangeError(res: RoanResponse<unknown>): { errorCode: string; errorMsg: string } {
  const code = res.errorCode ?? ''
  if (code === 'IDE_CODE_EXPIRED') {
    return { errorCode: code, errorMsg: '授权码已过期，请在 IDE 里重新授权' }
  }
  if (code === 'IDE_CODE_USED') {
    return { errorCode: code, errorMsg: '授权码已用过，请在 IDE 里重新授权' }
  }
  if (code === 'IDE_CODE_INVALID') {
    return { errorCode: code, errorMsg: '授权码无效，请检查是否复制完整' }
  }
  if (code === 'CONNECTOR_OWNER_REQUIRED') {
    return { errorCode: code, errorMsg: '该账号已不是调度中心成员，无法完成授权' }
  }
  if (code === 'NETWORK_ERROR') {
    return { errorCode: code, errorMsg: res.errorMsg || '无法连接调度中心，请检查网络或地址' }
  }
  return { errorCode: code || 'EXCHANGE_FAILED', errorMsg: res.errorMsg || '换取密钥失败，请重新授权' }
}

function applyReturnedBaseUrl(returned: string | undefined, fallback: string): string {
  const raw = typeof returned === 'string' ? returned.trim() : ''
  if (raw) {
    const normalized = normalizeRoanBaseUrl(raw)
    if (normalized.ok) {
      writeRoanSettings({ baseUrl: normalized.url })
      return normalized.url
    }
  }
  return fallback
}

function exchangeErrorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function currentSession(): PendingAuth | null {
  if (pending) {
    return pending
  }
  const persisted = readPersistedPending()
  if (!persisted) {
    return null
  }
  return {
    state: persisted.state,
    baseUrl: persisted.baseUrl,
    expiresAt: persisted.expiresAt,
    loopbackUrl: '',
    server: null,
    loopbackClosed: true,
    loopbackTimer: null,
    expiryTimer: null,
    completing: false
  }
}

async function processCallback(params: CallbackParams): Promise<WebAuthOutcome> {
  const session = currentSession()
  if (!session) {
    if (Date.now() - lastSuccessAt < 60_000) {
      return { ok: true, title: '已登录，可以回到 ROAN IDE', message: '已登录，可以回到 ROAN IDE' }
    }
    return fail('NO_PENDING_AUTH', '没有进行中的网页授权，请回到 ROAN IDE 重新点击「网页授权」')
  }
  if (session.completing) {
    return { ok: true, title: '正在完成授权', message: '正在完成授权，请稍候' }
  }
  if (session.expiresAt <= Date.now()) {
    clearPending()
    return fail('AUTH_EXPIRED', '授权会话已过期，请回到 ROAN IDE 重新点击「网页授权」')
  }
  if (!params.state || params.state !== session.state) {
    // state 不一致时不消费当前会话（可能是旧标签页的回调），只提示重新授权。
    const message = '授权回调校验失败（state 不匹配），请回到 ROAN IDE 重新点击「网页授权」'
    rememberResult({ ok: false, errorCode: 'STATE_MISMATCH', errorMsg: message })
    return { ok: false, title: '授权校验失败', message, errorCode: 'STATE_MISMATCH' }
  }
  if (params.error) {
    clearPending()
    if (params.error === 'access_denied') {
      return fail('ACCESS_DENIED', '已取消网页授权')
    }
    return fail('WEB_AUTH_ERROR', `网页授权失败：${params.error}`)
  }
  const code = params.code.trim()
  if (!code.startsWith('eci_')) {
    clearPending()
    return fail('IDE_CODE_INVALID', '授权码无效，请回到 ROAN IDE 重新点击「网页授权」')
  }
  if (handledCodes.has(code)) {
    return { ok: true, title: '已登录，可以回到 ROAN IDE', message: '已登录，可以回到 ROAN IDE' }
  }
  session.completing = true
  const baseUrl = session.baseUrl
  const res = await exchangeConnectCode(code, baseUrl)
  if (!res.ok) {
    clearPending()
    const mapped = mapExchangeError(res)
    return fail(mapped.errorCode, mapped.errorMsg)
  }
  const data = res.data
  if (!data || typeof data.key !== 'string' || !data.key) {
    clearPending()
    return fail('EXCHANGE_FAILED', '调度中心没有返回密钥，请重新授权')
  }
  try {
    await saveRoanKey(data.key)
  } catch (error) {
    clearPending()
    return fail(
      'KEYCHAIN_FAILED',
      `无法写入系统钥匙串：${exchangeErrorMessage(error)}`
    )
  }
  handledCodes.add(code)
  applyReturnedBaseUrl(data.base_url, baseUrl)
  lastSuccessAt = Date.now()
  clearPending()
  const status = await getRoanAuthStatus()
  broadcastAuth(status)
  lastResult = null
  broadcastWebAuthResult({ ok: true, auth: status })
  return { ok: true, title: '已登录，可以回到 ROAN IDE', message: '已登录，可以回到 ROAN IDE' }
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function respondHtml(res: ServerResponse, status: number, title: string, message: string): void {
  const body = `<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>ROAN IDE</title></head>
<body style="margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#fafafa;color:#18181b">
  <main style="max-width:560px;margin:15vh auto 0;padding:0 24px;text-align:center">
    <div style="width:48px;height:48px;margin:0 auto 16px;border-radius:12px;background:#4f46e5;color:#fff;font:700 14px ui-monospace,monospace;display:flex;align-items:center;justify-content:center">&gt;_</div>
    <h1 style="font-size:20px;margin:0 0 8px">${escapeHtml(title)}</h1>
    <p style="font-size:13px;color:#71717a;margin:0">${escapeHtml(message)}</p>
  </main>
</body>
</html>
`
  try {
    res.writeHead(status, {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store',
      'Content-Length': Buffer.byteLength(body)
    })
    res.end(body)
  } catch {
    // 浏览器已关闭连接时忽略。
  }
}

function handleLoopbackRequest(session: PendingAuth, req: IncomingMessage, res: ServerResponse): void {
  let url: URL
  try {
    url = new URL(req.url ?? '/', 'http://127.0.0.1')
  } catch {
    respondHtml(res, 400, '授权链接无效', '请回到 ROAN IDE 重新点击「网页授权」。')
    return
  }
  if (url.pathname === '/favicon.ico') {
    res.writeHead(204)
    res.end()
    return
  }
  if (url.pathname !== LOOPBACK_PATH) {
    respondHtml(res, 404, '页面不存在', '请回到 ROAN IDE 重新点击「网页授权」。')
    return
  }
  if (pending !== session || session.completing) {
    respondHtml(res, 200, '已登录，可以回到 ROAN IDE', '此页面可以关闭。')
    return
  }
  const params: CallbackParams = {
    code: url.searchParams.get('code') ?? '',
    state: url.searchParams.get('state') ?? '',
    error: url.searchParams.get('error') ?? ''
  }
  void processCallback(params)
    .then((outcome) => {
      if (outcome.ok) {
        respondHtml(res, 200, outcome.title, '此页面可以关闭。')
      } else {
        respondHtml(res, 400, outcome.title, `${outcome.message}。`)
      }
    })
    .catch(() => {
      respondHtml(res, 500, '授权未完成', '请回到 ROAN IDE 重新点击「网页授权」。')
    })
}

function startLoopback(session: PendingAuth): Promise<boolean> {
  return new Promise((resolve) => {
    let settled = false
    const finish = (ok: boolean): void => {
      if (!settled) {
        settled = true
        resolve(ok)
      }
    }
    const server = createServer((req, res) => handleLoopbackRequest(session, req, res))
    server.once('error', () => {
      session.loopbackClosed = true
      session.server = null
      finish(false)
    })
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      if (!address || typeof address === 'string') {
        session.loopbackClosed = true
        try {
          server.close()
        } catch {
          // 忽略
        }
        finish(false)
        return
      }
      session.server = server
      session.loopbackClosed = false
      session.loopbackUrl = `http://127.0.0.1:${address.port}${LOOPBACK_PATH}`
      session.loopbackTimer = setTimeout(() => closeLoopback(session), LOOPBACK_TTL_MS)
      session.loopbackTimer.unref?.()
      finish(true)
    })
  })
}

function createSession(baseUrl: string): PendingAuth {
  return {
    state: newState(),
    baseUrl,
    expiresAt: Date.now() + STATE_TTL_MS,
    loopbackUrl: '',
    server: null,
    loopbackClosed: true,
    loopbackTimer: null,
    expiryTimer: null,
    completing: false
  }
}

function scheduleExpiry(session: PendingAuth): void {
  session.expiryTimer = setTimeout(() => {
    if (pending === session && !session.completing) {
      clearPending()
      rememberResult({
        ok: false,
        errorCode: 'AUTH_TIMEOUT',
        errorMsg: '网页授权已超时，请重新点击「网页授权」'
      })
    }
  }, STATE_TTL_MS)
  session.expiryTimer.unref?.()
}

async function openAuthUrl(url: string): Promise<{ ok: true } | { ok: false; errorMsg: string }> {
  if (process.env.ROAN_WEB_AUTH_NO_BROWSER === '1') {
    // 自动化验收专用：不弹出系统浏览器，只返回打开地址供测试走服务端授权。
    return { ok: true }
  }
  try {
    await shell.openExternal(url)
    return { ok: true }
  } catch (error) {
    return { ok: false, errorMsg: `无法打开系统浏览器：${exchangeErrorMessage(error)}` }
  }
}

function buildConnectUrl(baseUrl: string, state: string, redirect: string): string {
  return `${baseUrl}/admin/connect/ide?state=${encodeURIComponent(state)}&redirect=${encodeURIComponent(redirect)}`
}

export async function startRoanWebAuth(
  rawBaseUrl?: string,
  options?: { loopback?: boolean }
): Promise<RoanWebAuthStartResult> {
  let baseUrl: string
  if (typeof rawBaseUrl === 'string' && rawBaseUrl.trim()) {
    const normalized = normalizeRoanBaseUrl(rawBaseUrl)
    if (!normalized.ok) {
      return { ok: false, errorCode: 'INVALID_BASE_URL', errorMsg: normalized.errorMsg }
    }
    baseUrl = normalized.url
    writeRoanSettings({ baseUrl })
  } else {
    baseUrl = roanBaseUrl()
  }
  const wantLoopback = options?.loopback === true
  const reuse =
    wantLoopback &&
    pending !== null &&
    pending.expiresAt > Date.now() &&
    !pending.completing &&
    pending.baseUrl === baseUrl &&
    !pending.loopbackClosed &&
    Boolean(pending.server)
  let session = pending
  if (!reuse) {
    clearPending()
    session = createSession(baseUrl)
    pending = session
    persistPending(session)
    await startLoopback(session)
    scheduleExpiry(session)
  }
  if (!session) {
    return { ok: false, errorCode: 'WEB_AUTH_FAILED', errorMsg: '无法开始网页授权' }
  }
  if (wantLoopback && !session.loopbackUrl) {
    return { ok: false, errorCode: 'LOOPBACK_FAILED', errorMsg: '无法启动本机回环监听' }
  }
  const redirect = wantLoopback ? session.loopbackUrl : APP_REDIRECT
  const url = buildConnectUrl(baseUrl, session.state, redirect)
  const opened = await openAuthUrl(url)
  if (!opened.ok) {
    clearPending()
    return { ok: false, errorCode: 'OPEN_BROWSER_FAILED', errorMsg: opened.errorMsg }
  }
  return {
    ok: true,
    url,
    loopbackUrl: session.loopbackUrl || undefined,
    mode: wantLoopback ? 'loopback' : 'app',
    expiresIn: Math.max(0, Math.floor((session.expiresAt - Date.now()) / 1000))
  }
}

export function cancelRoanWebAuth(): RoanActionResult {
  clearPending()
  return { ok: true }
}

/** 粘贴授权码（备用）：直接调 exchange，成功后写入钥匙串并广播登录态。 */
export async function exchangeRoanCode(
  rawCode: string,
  rawBaseUrl?: string
): Promise<RoanLoginResult> {
  const code = (rawCode ?? '').trim()
  if (!code) {
    return { ok: false, errorCode: 'EMPTY_CODE', errorMsg: '请粘贴授权码' }
  }
  if (!code.startsWith('eci_')) {
    return { ok: false, errorCode: 'IDE_CODE_INVALID', errorMsg: '授权码无效：应以 eci_ 开头' }
  }
  let baseUrl: string
  if (typeof rawBaseUrl === 'string' && rawBaseUrl.trim()) {
    const normalized = normalizeRoanBaseUrl(rawBaseUrl)
    if (!normalized.ok) {
      return { ok: false, errorCode: 'INVALID_BASE_URL', errorMsg: normalized.errorMsg }
    }
    baseUrl = normalized.url
    writeRoanSettings({ baseUrl })
  } else {
    baseUrl = roanBaseUrl()
  }
  const res = await exchangeConnectCode(code, baseUrl)
  if (!res.ok) {
    const mapped = mapExchangeError(res)
    return { ok: false, errorCode: mapped.errorCode, errorMsg: mapped.errorMsg }
  }
  const data = res.data
  if (!data || typeof data.key !== 'string' || !data.key) {
    return { ok: false, errorCode: 'EXCHANGE_FAILED', errorMsg: '调度中心没有返回密钥，请重新授权' }
  }
  try {
    await saveRoanKey(data.key)
  } catch (error) {
    return {
      ok: false,
      errorCode: 'KEYCHAIN_FAILED',
      errorMsg: `无法写入系统钥匙串：${exchangeErrorMessage(error)}`
    }
  }
  applyReturnedBaseUrl(data.base_url, baseUrl)
  clearPending()
  const status = await getRoanAuthStatus()
  broadcastAuth(status)
  return { ok: true, auth: status }
}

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
