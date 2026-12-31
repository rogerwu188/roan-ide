import { schedulerOrigin } from '../roan/scheduler-url'

export function botLinkId(value: string, site?: string): string | null {
  const input = value.trim()
  if (/^[A-Za-z0-9_-]{1,128}$/.test(input)) return input
  try {
    const url = new URL(input)
    if (url.username || url.password || url.search || url.hash) return null
    if (url.protocol === 'roan:' && url.host === 'bots') {
      return /^\/share\/([A-Za-z0-9_-]{1,128})\/?$/.exec(url.pathname)?.[1] ?? null
    }
    if (!site || schedulerOrigin(site) !== url.origin) return null
    return /^\/(?:v1\/)?bots\/share\/([A-Za-z0-9_-]{1,128})\/?$/.exec(url.pathname)?.[1] ?? null
  } catch {
    return null
  }
}
