import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../roan/scheduler-url'

const SHARE_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/

export function trustedSharingSite(candidate: string, activeSite: string): string | null {
  const origin = schedulerOrigin(candidate)
  if (!origin) {
    return null
  }
  return origin === schedulerOrigin(activeSite) ? origin : null
}

export type SkillShareLink = { id: string; origin: string }

function parseShareLink(
  value: string,
  kind: 'skills' | 'bots',
  activeSite: string
): SkillShareLink | null {
  const trimmed = value.trim()
  const current = schedulerOrigin(activeSite)
  if (!current) {
    return null
  }
  if (SHARE_ID_PATTERN.test(trimmed)) {
    return { id: trimmed, origin: current }
  }
  let url: URL
  try {
    url = new URL(trimmed)
  } catch {
    return null
  }
  if (url.username || url.password || url.hash || url.search || trimmed.includes('\\')) {
    return null
  }
  const deep = url.protocol === 'roan:'
  if (deep && url.host !== kind) {
    return null
  }
  const origin = deep ? current : trustedSharingSite(url.origin, current)
  if (!origin || (!deep && url.protocol !== 'https:' && url.protocol !== 'http:')) {
    return null
  }
  const path = deep ? url.pathname : url.pathname.slice(kind.length + 1)
  if (!deep && !url.pathname.startsWith(`/${kind}/`)) {
    return null
  }
  const id = path.match(/^\/share\/([A-Za-z0-9_-]{1,128})\/?$/)?.[1]
  return id ? { id, origin } : null
}

export const parseSkillShareLink = (value: string, activeSite = ROAN_DEFAULT_SCHEDULER_URL) =>
  parseShareLink(value, 'skills', activeSite)
export const parseSkillShareId = (value: string, activeSite = ROAN_DEFAULT_SCHEDULER_URL) =>
  parseSkillShareLink(value, activeSite)?.id ?? null
export const parseBotShareId = (value: string, activeSite = ROAN_DEFAULT_SCHEDULER_URL) =>
  parseShareLink(value, 'bots', activeSite)?.id ?? null

function shareIdFromArguments(
  argv: readonly string[],
  kind: 'skills' | 'bots',
  activeSite: string
): string | null {
  for (const value of argv) {
    if (!value.startsWith('roan:') && !value.startsWith('https:')) {
      continue
    }
    const link = parseShareLink(value, kind, activeSite)
    if (link) {
      return link.id
    }
  }
  return null
}

export const skillShareIdFromArguments = (
  argv: readonly string[],
  activeSite = ROAN_DEFAULT_SCHEDULER_URL
) => shareIdFromArguments(argv, 'skills', activeSite)
export const botShareIdFromArguments = (
  argv: readonly string[],
  activeSite = ROAN_DEFAULT_SCHEDULER_URL
) => shareIdFromArguments(argv, 'bots', activeSite)
