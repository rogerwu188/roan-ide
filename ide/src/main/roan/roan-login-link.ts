// roan://login?server=<调度中心地址>：调度中心网页「打开 ROAN IDE」按钮的深链。
// 纯函数，不依赖 electron，便于单测；授权与窗口激活在 roan-auth-links.ts。

/** 镜像站与主站都在这个域下。 */
export const ROAN_TRUSTED_DOMAIN = process.env.ROAN_TRUSTED_DOMAIN?.trim().toLowerCase() || ''

function parseUrl(raw: unknown): URL | null {
  if (typeof raw !== 'string' || !raw) {
    return null
  }
  try {
    return new URL(raw.trim())
  } catch {
    return null
  }
}

/** 任意 roan:// 链接（含 IDE 不认识的 host）。 */
export function isRoanSchemeUrl(raw: string): boolean {
  return parseUrl(raw)?.protocol === 'roan:'
}

/** 是否为 roan://login 深链（只认 login 这个 host，路径为空或 /）。 */
export function isRoanLoginDeepLinkUrl(raw: string): boolean {
  const parsed = parseUrl(raw)
  return (
    parsed !== null &&
    parsed.protocol === 'roan:' &&
    parsed.hostname === 'login' &&
    (parsed.pathname === '' || parsed.pathname === '/')
  )
}

/**
 * 规范化深链里的 server：必须是不带账号、路径、查询和片段的 https 源（深链不接受本机 http）。
 * 不带协议时按 https 处理。无效时返回 null。
 */
export function normalizeLoginServer(raw: string): string | null {
  const trimmed = (raw ?? '').trim().replace(/\/+$/, '')
  if (!trimmed) {
    return null
  }
  const withScheme = /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`
  const parsed = parseUrl(withScheme)
  if (
    !parsed ||
    parsed.protocol !== 'https:' ||
    !parsed.hostname ||
    parsed.username ||
    parsed.password ||
    parsed.search ||
    parsed.hash ||
    parsed.pathname !== '/'
  ) {
    return null
  }
  return parsed.origin
}

/** 取出 roan://login 的 server 参数并规范化；不是 login 链接、未带或无效时返回 null。 */
export function parseRoanLoginServer(raw: string): string | null {
  if (!isRoanLoginDeepLinkUrl(raw)) {
    return null
  }
  const server = parseUrl(raw)?.searchParams.get('server') ?? ''
  return normalizeLoginServer(server)
}

export function isRoanTrustedDomainHost(hostname: string): boolean {
  if (!ROAN_TRUSTED_DOMAIN) return false
  const host = hostname.toLowerCase()
  return host === ROAN_TRUSTED_DOMAIN || host.endsWith(`.${ROAN_TRUSTED_DOMAIN}`)
}

/** 深链服务器白名单：https，且主机为 roan.example.com / *.roan.example.com，或与 IDE 已保存的服务器同源。 */
export function isTrustedLoginServer(server: string, savedServers: readonly string[]): boolean {
  const normalized = normalizeLoginServer(server)
  if (!normalized) {
    return false
  }
  if (isRoanTrustedDomainHost(new URL(normalized).hostname)) {
    return true
  }
  return savedServers.some((saved) => {
    const parsed = parseUrl(saved)
    return parsed?.protocol === 'https:' && parsed.origin === normalized
  })
}

export function sameServerOrigin(a: string, b: string): boolean {
  const left = parseUrl(a)
  const right = parseUrl(b)
  if (left && right) {
    return left.origin === right.origin
  }
  return a.replace(/\/+$/, '') === b.replace(/\/+$/, '')
}
