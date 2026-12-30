const DAY_MS = 86_400_000

export function utcDay(ms: number): number {
  return Math.floor(ms / DAY_MS)
}

// Scheduler timestamps without a zone also represent UTC. Preserve explicit offsets.
export function parseRoanTimestamp(value: unknown): number {
  if (typeof value !== 'string') {
    return Number.NaN
  }
  const iso = value.trim().replace(' ', 'T')
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) {
    return Date.parse(iso)
  }
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/i.test(iso)) {
    return Number.NaN
  }
  return Date.parse(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : `${iso}Z`)
}

export function formatRoanTime(
  value: string | number | null | undefined,
  today: number,
  context: 'list' | 'standalone' = 'standalone'
): string {
  if (value == null || value === '') {
    return ''
  }
  const ms = typeof value === 'number' ? value : parseRoanTimestamp(value)
  const date = new Date(ms)
  if (Number.isNaN(date.getTime())) {
    return typeof value === 'string' ? value : ''
  }

  const iso = date.toISOString()
  const day = utcDay(ms) === today ? '' : `${iso.slice(5, 10)} `
  return day + iso.slice(11, 16) + (context === 'list' ? '' : ' UTC')
}
