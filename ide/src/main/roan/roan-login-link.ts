// roan://login?server=<调度中心地址>：调度中心网页「打开 ROAN IDE」按钮的深链。
// 纯函数，不依赖 electron，便于单测；授权与窗口激活在 roan-auth-links.ts。

import { schedulerOrigin } from '../../shared/roan/scheduler-url'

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
    !parsed.username &&
    !parsed.password &&
    !parsed.port &&
    !parsed.hash &&
    (parsed.pathname === '' || parsed.pathname === '/')
  )
}

export function normalizeLoginServer(raw: string): string | null {
  const server = schedulerOrigin(raw)
  return server?.startsWith('https://') ? server : null
}

export function parseRoanLoginServer(raw: string): string | null {
  if (!isRoanLoginDeepLinkUrl(raw)) {
    return null
  }
  const params = new URL(raw).searchParams
  const candidates = [
    ...params.getAll('server'),
    ...params.getAll('site'),
    ...params.getAll('base_url')
  ]
  return candidates.length === 1 ? normalizeLoginServer(candidates[0]) : null
}
