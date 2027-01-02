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

export type SlotMachine = {
  host: string
  online: boolean
  machine?: { pool_state?: string }
  slot_running?: number
  slot_available?: number
  slot_total?: number
  groups?: { adapter: string; available?: number }[]
}

export type SlotCounts = {
  available?: number
  free?: number
  total?: number
  running?: number
  slot_available?: number
  machines?: SlotMachine[]
}
export type PoolOverview = SlotCounts & {
  slots?: SlotCounts
  api_channels?: PoolChannel[]
  terminals?: PoolTerminal[]
}

export function slotCount(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : undefined
}

export function overviewCounts(summary?: PoolOverview) {
  const slots = summary?.slots ?? summary
  const { available, free, total, running } = slots ?? {}
  const usable = slotCount(slots?.slot_available)
  if (usable != null) {
    // /v1/slots 的 running 可能包含非公共终端，网页优先统计在线公共终端的在用数。
    const active = slots?.machines?.filter(
      (m) => m.online && (m.machine?.pool_state || 'public') === 'public'
    )
    const used = active?.every((m) => slotCount(m.slot_running) != null)
      ? active.reduce((sum, m) => sum + (m.slot_running ?? 0), 0)
      : running ?? 0
    return { total: used + usable, idle: usable }
  }
  const idle =
    available ?? free ?? (total != null && running != null ? Math.max(0, total - running) : null)
  return typeof total === 'number' && typeof idle === 'number' ? { total, idle } : undefined
}

export function poolSlots(summary?: PoolOverview): SlotCounts | undefined {
  const counts = overviewCounts(summary)
  if (!counts) return
  // 只传递终端工位数字，不把工位图中的任务和项目明细带到渲染进程。
  const machines = (summary?.slots ?? summary)?.machines
    ?.filter((m) => m.slot_available != null)
    .map(({ host, online, slot_running, slot_available, slot_total, groups }) => ({
      host,
      online,
      slot_running,
      slot_available,
      slot_total,
      groups: groups?.map(({ adapter, available }) => ({ adapter, available }))
    }))
  return { total: counts.total, available: counts.idle, machines }
}
