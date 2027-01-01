export type PoolProvider = 'claude' | 'gpt' | 'gemini'
export type PoolAccess = {
  state: 'subscription' | 'api' | 'signed_out' | 'quota' | 'off' | 'offline' | 'unknown'
  label: string
  label_en: string
}
export type PoolTerminal = {
  host: string
  name: string
  number: string | number
  type: 'physical' | 'cloud'
  access: Partial<Record<PoolProvider, PoolAccess>>
}
export type PoolChannel = {
  id: string | number
  name: string
  kind: string
  kind_label: string
  status: 'ok' | 'off' | 'quota' | 'error' | 'waiting'
  status_label: string
  status_label_en: string
  serves: (PoolProvider | 'image' | 'video')[]
  models: { id: string; name: string }[]
}

export type SlotCounts = {
  available?: number
  free?: number
  total?: number
  running?: number
}
export type PoolOverview = SlotCounts & {
  slots?: SlotCounts
  api_channels?: PoolChannel[]
  terminals?: PoolTerminal[]
}

export function overviewCounts(summary?: PoolOverview) {
  const { available, free, total, running } = summary?.slots ?? summary ?? {}
  const idle =
    available ?? free ?? (total != null && running != null ? Math.max(0, total - running) : null)
  return typeof total === 'number' && typeof idle === 'number' ? { total, idle } : undefined
}
