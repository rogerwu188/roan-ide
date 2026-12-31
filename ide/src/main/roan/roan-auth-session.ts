import { mainI18n, translateMain } from '../i18n/main-translate'
import { schedulerOrigin } from '../../shared/roan/scheduler-url'
import { app } from 'electron'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import { randomBytes } from 'node:crypto'
import { readFileSync, unlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

export const STATE_TTL_MS = 5 * 60 * 1000
const LOOPBACK_TTL_MS = 2 * 60 * 1000

const LOOPBACK_PATH = '/callback'
const PENDING_FILE = 'roan-web-auth-pending.json'
const STATE_RE = /^[A-Za-z0-9._~-]{8,256}$/

export type PendingAuth = {
  email?: string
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

type PersistedPending = {
  state: string
  baseUrl: string
  expiresAt: number
}

export type CallbackParams = {
  code: string
  state: string
  error: string
}

export type WebAuthOutcome = {
  ok: boolean
  title: string
  message: string
  errorCode?: string
}

function pendingFilePath(): string {
  return join(app.getPath('userData'), PENDING_FILE)
}

function newState(): string {
  return randomBytes(24).toString('base64url')
}

export function persistPending(session: PendingAuth): void {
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

export function clearPersistedPending(): void {
  try {
    unlinkSync(pendingFilePath())
  } catch {
    // 不存在时忽略。
  }
}

export function readPersistedPending(): PersistedPending | null {
  try {
    const raw = JSON.parse(readFileSync(pendingFilePath(), 'utf8')) as Partial<PersistedPending>
    if (
      typeof raw.state === 'string' &&
      STATE_RE.test(raw.state) &&
      typeof raw.baseUrl === 'string' &&
      schedulerOrigin(raw.baseUrl) === raw.baseUrl &&
      raw.baseUrl.startsWith('https://') &&
      typeof raw.expiresAt === 'number'
    ) {
      return { state: raw.state, baseUrl: raw.baseUrl, expiresAt: raw.expiresAt }
    }
  } catch {
    // 损坏或不存在都当作没有待处理会话。
  }
  return null
}

export function closeLoopback(session: PendingAuth): void {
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

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function respondHtml(res: ServerResponse, status: number, title: string, message: string): void {
  const body = `<!doctype html>
<html lang="${escapeHtml(mainI18n.language)}">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>ROAN IDE</title></head>
<body style="margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#fafafa;color:#18181b">
  <main style="max-width:560px;margin:15vh auto 0;padding:0 24px;text-align:center">
    <div style="width:48px;height:48px;margin:0 auto 16px;border-radius:12px;background:linear-gradient(#171826,#090A10);display:flex;align-items:center;justify-content:center"><svg width="33" height="29" viewBox="210 247 604 530" aria-hidden="true"><g fill="none" stroke-linecap="round" stroke-linejoin="round" stroke-width="84"><path d="M294 693 V331 H435 a99 99 0 0 1 0 198 H294 M419 529 L540 693" stroke="#ffffff"/><path d="M652 693 H730" stroke="#6F66FF"/></g></svg></div>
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

type CompleteAuth = (params: CallbackParams) => Promise<WebAuthOutcome>

function handleLoopbackRequest(
  processCallback: CompleteAuth,
  session: PendingAuth,
  req: IncomingMessage,
  res: ServerResponse
): void {
  let url: URL
  try {
    url = new URL(req.url ?? '/', 'http://127.0.0.1')
  } catch {
    respondHtml(
      res,
      400,
      translateMain('roan.invalidAuthorizationLink', 'Invalid authorization link'),
      translateMain(
        'roan.returnToROANIDEAndSelectAuthorizeIn',
        'Return to ROAN IDE and select Authorize in browser again.'
      )
    )
    return
  }
  if (url.pathname === '/favicon.ico') {
    res.writeHead(204)
    res.end()
    return
  }
  if (url.pathname !== LOOPBACK_PATH) {
    respondHtml(
      res,
      404,
      translateMain('roan.pageNotFound', 'Page not found'),
      translateMain(
        'roan.returnToROANIDEAndSelectAuthorizeIn',
        'Return to ROAN IDE and select Authorize in browser again.'
      )
    )
    return
  }
  if (session.loopbackClosed || session.completing) {
    respondHtml(
      res,
      200,
      translateMain('roan.signedInReturnToROANIDE', 'Signed in. Return to ROAN IDE.'),
      translateMain('roan.youCanCloseThisPage', 'You can close this page.')
    )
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
        respondHtml(
          res,
          200,
          outcome.title,
          translateMain('roan.youCanCloseThisPage', 'You can close this page.')
        )
      } else {
        respondHtml(res, 400, outcome.title, `${outcome.message}。`)
      }
    })
    .catch(() => {
      respondHtml(
        res,
        500,
        translateMain('roan.authorizationIncomplete', 'Authorization incomplete'),
        translateMain(
          'roan.returnToROANIDEAndSelectAuthorizeIn',
          'Return to ROAN IDE and select Authorize in browser again.'
        )
      )
    })
}

export function startLoopback(
  session: PendingAuth,
  processCallback: CompleteAuth
): Promise<boolean> {
  return new Promise((resolve) => {
    let settled = false
    const finish = (ok: boolean): void => {
      if (!settled) {
        settled = true
        resolve(ok)
      }
    }
    const server = createServer((req, res) =>
      handleLoopbackRequest(processCallback, session, req, res)
    )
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

export function createSession(baseUrl: string): PendingAuth {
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
