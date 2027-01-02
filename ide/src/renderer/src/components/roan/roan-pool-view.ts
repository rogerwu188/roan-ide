import { serverText } from './server-text'
import { translate } from '@/i18n/i18n'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import {
  overviewCounts,
  slotCount,
  type PoolOverview,
  type PoolAccess
} from '../../../../shared/roan/pool-summary'
import { taskModels } from './execution-model'
import type { RoanTaskDetail, RoanWorker } from '../../../../shared/roan/types'

export const POOL_ADAPTERS = ['claude_code', 'codex', 'gemini'] as const
export type PoolAdapter = (typeof POOL_ADAPTERS)[number]

export const ADAPTER_LABELS: Record<string, string> = {
  claude_code: 'Claude',
  codex: 'Codex',
  gemini: 'Gemini'
}

export function adapterLabel(adapter: string | null | undefined): string {
  if (!adapter) {
    return '—'
  }
  return ADAPTER_LABELS[adapter] ?? adapter
}

/** ok 可接单；busy 工位已占满；quota 额度耗尽；auth 未登录；offline 机器离线；
 *  down 服务端给出的其他不可用原因；unknown 不可用但原因未返回；absent 未接入（未安装或未上报）。 */
export type ExecutorKind =
  | 'ok'
  | 'busy'
  | 'quota'
  | 'auth'
  | 'offline'
  | 'down'
  | 'unknown'
  | 'absent'

export type ExecutorState = {
  adapter: PoolAdapter
  kind: ExecutorKind
  /** 服务端原文标签（status_label / health_label），没有时为本地固定文案。 */
  label: string
  /** 仅额度耗尽时：服务端 recovery_label 原文（「预计 … UTC 恢复」或「恢复时间未知」）。 */
  recovery: string | null
  free: number
  available: number
  running: number
  total: number
}

type UsageEntry = {
  adapter?: string
  health?: string | null
  health_label?: string | null
  usable?: boolean
  blocked?: boolean
  recovery_label?: string | null
}

type CapacityEntry = {
  adapter?: string
  total?: number
  free?: number
  running?: number
  available?: number
  reason?: string | null
  status_label?: string | null
  recovery_label?: string | null
}

function list<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value.filter((x) => x && typeof x === 'object') as T[]) : []
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function count(value: unknown): number {
  const n = num(value)
  return n != null && n > 0 ? Math.floor(n) : 0
}

const QUOTA_LABEL = '额度用尽'
const AUTH_LABELS = new Set(['未登录'])
const ABSENT_LABELS = new Set(['未安装'])
const OFFLINE_LABELS = new Set(['离线', '已吊销'])

function classify(label: string | null, health: string | null): ExecutorKind | null {
  if (health === 'missing' || (label && ABSENT_LABELS.has(label))) {
    return 'absent'
  }
  if (health === 'quota' || label === QUOTA_LABEL) {
    return 'quota'
  }
  if (health === 'auth' || (label && AUTH_LABELS.has(label))) {
    return 'auth'
  }
  if (label && OFFLINE_LABELS.has(label)) {
    return 'offline'
  }
  return null
}

const KIND_TEXT: Record<ExecutorKind, string> = {
  get ok() {
    return translate('roan.available', 'Available')
  },
  get busy() {
    return translate('roan.busy', 'Busy')
  },
  get quota() {
    return translate('roan.quotaExhausted560', 'Quota exhausted')
  },
  get auth() {
    return translate('roan.poolSignedOut', 'Signed out')
  },
  get offline() {
    return translate('roan.offline', 'Offline')
  },
  get down() {
    return translate('roan.unavailable562', 'Unavailable')
  },
  get unknown() {
    return translate('roan.unavailableUnknownReason', 'Unavailable (unknown reason)')
  },
  get absent() {
    return translate('roan.notConnected', 'Not connected')
  }
}

export function kindText(kind: ExecutorKind): string {
  return KIND_TEXT[kind]
}

/** 一个 worker 视图上某个执行器的状态（机器级数字，同一 host 的 worker 相同）。 */
export function executorState(worker: RoanWorker, adapter: PoolAdapter): ExecutorState {
  const usage = list<UsageEntry>(worker.usage).find((u) => u.adapter === adapter)
  const cap = list<CapacityEntry>(worker.executor_capacity).find((c) => c.adapter === adapter)
  const slot = (worker.slots ?? []).find((s) => s.adapter === adapter)
  const listed = (worker.adapters ?? []).includes(adapter)
  const online = worker.status === 'online'

  const total = cap ? count(cap.total) : slot ? count(slot.slots) : 0
  const running = count(
    num(cap?.running) ?? (num(cap?.free) != null ? total - count(cap?.free) : slot?.running)
  )
  const free = num(cap?.free) != null ? count(cap?.free) : Math.max(0, total - running)
  const base = { adapter, free, available: slotCount(cap?.available) ?? free, running, total }

  if (!listed && !cap && !usage && !slot) {
    return {
      ...base,
      kind: 'absent',
      label: translate('roan.notConnected', 'Not connected'),
      recovery: null
    }
  }
  const rawLabel = str(cap?.status_label) ?? str(usage?.health_label)
  const label = serverText(cap, 'status_label') || serverText(usage, 'health_label') || null
  const health = str(usage?.health)
  if (!online) {
    return {
      ...base,
      kind: 'offline',
      label:
        label && classify(rawLabel, null) === 'offline'
          ? label
          : translate('roan.offline', 'Offline'),
      recovery: null
    }
  }
  const kind = classify(rawLabel, health)
  if (kind === 'absent') {
    return {
      ...base,
      kind,
      label: label ?? translate('roan.notInstalled', 'Not installed'),
      recovery: null
    }
  }
  // executor_capacity.reason 非空即服务端判定此刻不能接单；旧服务端只看 usage.blocked / usable
  const blocked = cap
    ? Boolean(str(cap.reason))
    : Boolean(usage?.blocked) || usage?.usable === false
  if (kind === 'quota') {
    const recovery =
      serverText(cap, 'recovery_label') ||
      serverText(usage, 'recovery_label') ||
      translate('roan.recoveryTimeUnknown', 'Recovery time unknown')
    return { ...base, kind, label: label ?? KIND_TEXT.quota, recovery }
  }
  if (kind === 'auth' || kind === 'offline') {
    return { ...base, kind, label: label ?? KIND_TEXT[kind], recovery: null }
  }
  if (total === 0 && !blocked) {
    return {
      ...base,
      kind: 'down',
      label: label ?? translate('roan.noSlots', 'No slots'),
      recovery: null
    }
  }
  if (blocked) {
    return label && rawLabel !== '可用'
      ? { ...base, kind: 'down', label, recovery: null }
      : { ...base, kind: 'unknown', label: KIND_TEXT.unknown, recovery: null }
  }
  if (total > 0 && free === 0) {
    return { ...base, kind: 'busy', label: label ?? translate('roan.busy', 'Busy'), recovery: null }
  }
  return {
    ...base,
    kind: 'ok',
    label: label ?? translate('roan.available', 'Available'),
    recovery: null
  }
}

export type AdapterSummary = {
  adapter: PoolAdapter
  running: number
  /** 在线机器上能接单的空闲工位（available；旧服务端用 free）。 */
  idle: number
  /** 在线机器上该执行器的工位总数。 */
  total: number
  /** 各状态的机器台数（在线机器，未接入另计）。 */
  machines: Partial<Record<ExecutorKind, number>>
  /** 额度耗尽的恢复时间，服务端原文去重。 */
  recoveries: string[]
}

export type PoolSummary = {
  machinesOnline: number
  machinesTotal: number
  idle: number
  total: number
  adapters: AdapterSummary[]
}

function groupWorkers(workers: RoanWorker[]) {
  const hosts = new Map<string, RoanWorker[]>()
  for (const w of workers) {
    if (w.status === 'revoked') continue
    const key = w.host || w.id
    const group = hosts.get(key) ?? []
    group.push(w)
    hosts.set(key, group)
  }
  return hosts
}

/** 按机器（host）合并：revoked 的 worker 不计；在线 = 该机器任一 worker 在线。 */
export function summarizePool(workers: RoanWorker[]): PoolSummary {
  const hosts = groupWorkers(workers)
  const adapters: AdapterSummary[] = POOL_ADAPTERS.map((adapter) => ({
    adapter,
    running: 0,
    idle: 0,
    total: 0,
    machines: {},
    recoveries: []
  }))
  let online = 0
  let total = 0
  let idle = 0
  for (const group of hosts.values()) {
    const live = group.filter((w) => w.status === 'online')
    if (live.length === 0) {
      continue
    }
    online += 1
    const primary = live[0]
    const available = slotCount(primary.slot_available)
    let hostTotal = 0
    let hostRunning = 0
    let hostIdle = 0
    for (const summary of adapters) {
      // 机器级数字：取第一个已上报该执行器的在线 worker，避免同机多 worker 重复计数
      const states = live.map((w) => executorState(w, summary.adapter))
      const state = states.find((s) => s.kind !== 'absent') ?? states[0]
      summary.machines[state.kind] = (summary.machines[state.kind] ?? 0) + 1
      if (state.kind === 'absent') {
        continue
      }
      summary.total += state.total
      summary.running += state.running
      hostTotal += state.total
      hostRunning += state.running
      if (state.kind === 'ok') {
        const free = Math.min(state.available, available ?? state.available)
        summary.idle += free
        hostIdle += free
      }
      if (
        state.kind === 'quota' &&
        state.recovery &&
        !summary.recoveries.includes(state.recovery)
      ) {
        summary.recoveries.push(state.recovery)
      }
    }
    if (available == null) {
      total += hostTotal
      idle += hostIdle
    } else if (!primary.machine?.pool_state || primary.machine.pool_state === 'public') {
      total += (primary.slot_running ?? primary.running ?? hostRunning) + available
      idle += available
    }
  }
  return {
    machinesOnline: online,
    machinesTotal: hosts.size,
    idle,
    total,
    adapters
  }
}

const PROVIDERS = { claude_code: 'claude', codex: 'gpt', gemini: 'gemini' } as const
export const PROVIDER_NAMES = { claude: 'Claude', gpt: 'GPT', gemini: 'Gemini' }

function legacyAccess(state: ExecutorState): PoolAccess['state'] {
  switch (state.kind) {
    case 'ok':
    case 'busy':
      return 'subscription'
    case 'auth':
    case 'absent':
      return 'signed_out'
    case 'quota':
    case 'offline':
      return state.kind
    default:
      return 'unknown'
  }
}

export function poolView(workers: RoanWorker[], summary?: PoolOverview) {
  const groups = groupWorkers(workers)
  const details = new Map(summary?.terminals?.map((terminal) => [terminal.host, terminal]))
  const machines = new Map((summary?.slots ?? summary)?.machines?.map((m) => [m.host, m]))
  for (const host of [...details.keys(), ...machines.keys()]) {
    if (!groups.has(host)) groups.set(host, [])
  }

  const subscriptions = POOL_ADAPTERS.map((adapter) => ({
    adapter,
    provider: PROVIDERS[adapter],
    signedIn: 0,
    idle: 0
  }))
  const terminals = Array.from(groups, ([host, group]) => {
    const live = group.filter((w) => w.status === 'online')
    const primary = live[0] ?? group[0]
    const detail = details.get(host)
    const machine = machines.get(host)
    const online = group.length ? live.length > 0 && machine?.online !== false : !!machine?.online
    const available = online
      ? slotCount(machine?.slot_available) ?? slotCount(primary?.slot_available)
      : undefined
    const poolState = machine?.machine?.pool_state ?? primary?.machine?.pool_state
    const access = subscriptions.map((account) => {
      const { adapter, provider } = account
      const candidates = (online ? live : group).map((worker) => executorState(worker, adapter))
      const capacity = candidates.find((item) => item.kind !== 'absent') ?? candidates[0]
      const info = detail?.access?.[provider]
      const state = info?.state ?? (capacity ? legacyAccess(capacity) : 'unknown')
      if (online && state === 'subscription') {
        account.signedIn++
        const model = machine?.groups?.find((g) => g.adapter === adapter)
        const idle = slotCount(model?.available) ?? capacity?.available ?? 0
        account.idle += Math.min(idle, available ?? idle)
      }
      return { provider, state, info, capacity }
    })
    const ages = (online ? live : group).flatMap((w) =>
      w.heartbeat_age_s == null ? [] : [w.heartbeat_age_s]
    )
    const tasks = new Map(
      group.flatMap((w) => w.running_tasks ?? []).map((task) => [task.id, task])
    )
    const running =
      machine?.slot_running ??
      primary?.slot_running ??
      primary?.running ??
      access.reduce((sum, row) => sum + (row.capacity?.running ?? 0), 0)
    // 同一终端的各模型共享可接任务数，离线终端和旧站点沿用配置数。
    const total =
      available != null
        ? running + available
        : machine?.slot_total ??
          primary?.slot_total ??
          access.reduce((sum, row) => sum + (row.capacity?.total ?? 0), 0)
    return {
      host,
      online,
      inPool: available == null || !poolState || poolState === 'public',
      detail,
      access,
      name: detail?.name || primary?.worker_label || primary?.name || host,
      age: ages.length ? Math.min(...ages) : null,
      total,
      running,
      tasks: [...tasks.values()]
    }
  })
  const live = terminals.filter((terminal) => terminal.online)
  const shared = live.filter((terminal) => terminal.inPool)
  const counts = overviewCounts(summary) ?? {
    total: shared.reduce((sum, terminal) => sum + terminal.total, 0),
    idle: shared.reduce((sum, terminal) => sum + Math.max(0, terminal.total - terminal.running), 0)
  }
  return { terminals, online: live.length, subscriptions, counts }
}

export function poolUsage(workers: RoanWorker[]) {
  const pool = summarizePool(workers)
  return pool.adapters
    .filter((a) => a.adapter !== 'gemini')
    .map(({ adapter, running, total, machines }) => {
      const connected = pool.machinesOnline - (machines.absent ?? 0)
      return {
        adapter,
        running,
        total,
        exhausted: connected > 0 && machines.quota === connected
      }
    })
}

// ---------------------------------------------------------------- 任务详情

/** handoff_reason 代码 → 短文案（按服务端 continuation.REASONS 缩写）。 */
export const HANDOFF_TEXT: Record<string, string> = {
  get unbound() {
    return translate(
      'roan.noPreviousSessionContinuingFromTheOriginalBase',
      'No previous session. Continuing from the original base.'
    )
  },
  get unclaimed() {
    return translate(
      'roan.previousTurnCanceledBeforePickupUsingTheOriginal',
      'Previous turn canceled before pickup. Using the original base.'
    )
  },
  get checkpoint() {
    return translate(
      'roan.onlyTheTerminalWithTheUnpushedCheckpointCan',
      'Only the terminal with the unpushed checkpoint can resume'
    )
  },
  get offline() {
    return translate('roan.originalTerminalOffline', 'Original terminal offline')
  },
  get quota() {
    return translate('roan.originalExecutorOutOfQuota', 'Original executor out of quota')
  },
  get unavailable() {
    return translate('roan.originalExecutorUnavailable', 'Original executor unavailable')
  },
  get busy() {
    return translate(
      'roan.originalSessionQueuedFor15Minutes',
      'Original session queued for 15 minutes'
    )
  },
  get unpolled() {
    return translate(
      'roan.originalSlotOnlineButTaskNotClaimed',
      'Original slot online but task not claimed'
    )
  },
  get requested() {
    return translate(
      'roan.continuingWithTheSelectedExecutor',
      'Continuing with the selected executor'
    )
  }
}

export type InsightRow = { key: string; label: string; value: string; tone?: 'warn' | 'muted' }

type TokenUsage = {
  state?: string
  input_tokens?: number | null
  output_tokens?: number | null
  cache_read_tokens?: number | null
  cache_write_tokens?: number | null
  cache_hit_rate?: number | null
  total_tokens?: number | null
  note?: string | null
  usd?: unknown
}

type Stop = { reason?: string; worker_id?: string; published?: unknown; commit_sha?: unknown }

const compactTokens = { notation: 'compact', maximumFractionDigits: 2 } as const
const standardTokens = { maximumFractionDigits: 2 }
const percentFormat = { style: 'percent', maximumFractionDigits: 1 } as const
const usdOptions = { minimumFractionDigits: 2, maximumFractionDigits: 6 }

export function formatTokens(v: number): string {
  return uiNumberFormat(v >= 10000 ? compactTokens : standardTokens).format(v)
}

const UNFINISHED = new Set(['queued', 'leased', 'running'])

function tokenText(detail: RoanTaskDetail): InsightRow | null {
  const u = detail.token_usage as TokenUsage | null | undefined
  if (!u || typeof u !== 'object') {
    return detail.kind === 'inbox'
      ? null
      : {
          key: 'tokens',
          label: translate('roan.tokens', 'Tokens'),
          value: translate('roan.notReturned', 'Not returned'),
          tone: 'muted'
        }
  }
  if (u.state === 'pending') {
    return {
      key: 'tokens',
      label: translate('roan.tokens', 'Tokens'),
      value: UNFINISHED.has(String(detail.status))
        ? translate('roan.availableAfterCompletion', 'Available after completion')
        : translate('roan.notReported', 'Not reported'),
      tone: 'muted'
    }
  }
  if (u.state === 'unreported') {
    return {
      key: 'tokens',
      label: translate('roan.tokens', 'Tokens'),
      value: translate('roan.notReported', 'Not reported'),
      tone: 'muted'
    }
  }
  const n = (v: unknown): string =>
    num(v) == null ? translate('roan.notReported', 'Not reported') : formatTokens(num(v) as number)
  const parts = [
    translate('roan.input', 'Input {{value0}}', { value0: n(u.input_tokens) }),
    translate('roan.output', 'Output {{value0}}', { value0: n(u.output_tokens) }),
    translate('roan.cacheRead', 'Cache read {{value0}}', { value0: n(u.cache_read_tokens) })
  ]
  if (num(u.cache_write_tokens) != null) {
    parts.push(
      translate('roan.cacheWrite', 'Cache write {{value0}}', { value0: n(u.cache_write_tokens) })
    )
  }
  const rate = num(u.cache_hit_rate)
  parts.push(
    translate('roan.hits', 'Hits {{value0}}', {
      value0:
        rate == null
          ? translate('roan.notReported', 'Not reported')
          : uiNumberFormat(percentFormat).format(rate)
    })
  )
  if (num(u.input_tokens) == null && num(u.output_tokens) == null && num(u.total_tokens) != null) {
    parts.unshift(translate('roan.total', 'Total {{value0}}', { value0: n(u.total_tokens) }))
  }
  if (u.state === 'partial') {
    parts.push(
      translate('roan.partialData', 'Partial data') +
        (serverText(u, 'note') ? ` · ${serverText(u, 'note')}` : '')
    )
  }
  return {
    key: 'tokens',
    label: translate('roan.tokens', 'Tokens'),
    value: parts.join(' · '),
    tone: u.state === 'partial' ? 'warn' : undefined
  }
}

const usdFormat = () => uiNumberFormat(usdOptions)

/**
 * 美元估算只取服务端正式报价字段（与 /v1/usage 相同的 usd 结构：{ total, missing }，位于 token_usage.usd 或
 * 顶层 usd）。字段缺失 = 服务端未报价；total 为 null = 缺报；0 显示 $0.00。本地不按 Token 估算。
 */
function usdText(detail: RoanTaskDetail): InsightRow | null {
  if (detail.kind === 'inbox') {
    return null
  }
  const usage = detail.token_usage as TokenUsage | null | undefined
  const raw = (usage && typeof usage === 'object' ? usage.usd : undefined) ?? detail.usd
  if (raw === undefined) {
    return {
      key: 'usd',
      label: translate('roan.estimatedUSD', 'Estimated USD'),
      value: translate('roan.noPriceFromServer', 'No price from server'),
      tone: 'muted'
    }
  }
  const usd =
    raw && typeof raw === 'object' ? (raw as { total?: unknown; missing?: unknown }) : null
  const total = usd ? usd.total : raw
  const missing = usd ? count(usd.missing) : 0
  const amount = num(total)
  if (amount == null || amount < 0) {
    return {
      key: 'usd',
      label: translate('roan.estimatedUSD', 'Estimated USD'),
      value:
        translate('roan.missing', 'Missing') +
        (missing
          ? translate('roan.unpriced', '({{value0}} unpriced)', {
              value0: uiNumberFormat().format(missing)
            })
          : ''),
      tone: 'warn'
    }
  }
  const text =
    amount > 0 && amount < 0.000001
      ? `<${usdFormat().format(0.000001)}`
      : usdFormat().format(amount)
  return {
    key: 'usd',
    label: translate('roan.estimatedUSD', 'Estimated USD'),
    value: `USD ${text}${
      missing
        ? translate('roan.moreUnpriced', '({{value0}} more unpriced)', {
            value0: uiNumberFormat().format(missing)
          })
        : ''
    }`,
    tone: missing ? 'warn' : undefined
  }
}

function checkpointOf(stops: unknown): Stop | null {
  const items = list<Stop>(stops)
  for (let i = items.length - 1; i >= 0; i -= 1) {
    const x = items[i]
    if (
      ['AGENT_SIGTERM', 'QUOTA', 'MODEL_LIMIT'].includes(String(x.reason)) &&
      str(x.worker_id) &&
      typeof x.published === 'boolean' &&
      typeof x.commit_sha === 'string' &&
      /^[0-9a-f]{40}$/.test(x.commit_sha)
    ) {
      return x
    }
  }
  return null
}

/** 任务详情回执前的简要信息；每行都对应服务端字段，没有证据的行不显示。 */
export function taskInsight(detail: RoanTaskDetail, t = translate): InsightRow[] {
  const rows: InsightRow[] = []
  const status = String(detail.status ?? '')

  if (status === 'queued') {
    const reason = serverText(detail, 'queue_reason_text') || null
    rows.push({
      key: 'queue',
      label: t('roan.queueReason', 'Queue reason'),
      value: reason ?? t('roan.notProvidedByServer', 'Not provided by server'),
      tone: reason ? 'warn' : 'muted'
    })
    const position = num(detail.queue_position)
    const note = serverText(detail, 'queue_note')
    rows.push({
      key: 'position',
      label: t('roan.queuePosition591', 'Queue position'),
      value:
        (position != null
          ? t('roan.label592', '#{{value0}}', {
              value0: uiNumberFormat().format(position)
            })
          : t('roan.positionUnavailable', 'Position unavailable')) + (note ? ` · ${note}` : ''),
      tone: position != null ? undefined : 'muted'
    })
  }

  if (detail.kind !== 'inbox') {
    const machine = str(detail.worker_label)
    const { adapter, legacy, requested, measured, confirmed, summary } = taskModels(detail)
    const source =
      confirmed || legacy || measured
        ? t('roan.reportedByExecutor', 'Reported by executor')
        : requested
          ? t('roan.launchRequest', 'Launch request')
          : summary
    rows.push({
      key: 'exec',
      label: legacy
        ? t('roan.executorRecord', 'Executor record')
        : t('roan.execution', 'Execution'),
      value: [
        machine ??
          (status === 'queued'
            ? t('roan.awaitingAssignment', 'Awaiting assignment')
            : t('roan.unassigned', 'Unassigned')),
        adapter ? adapterLabel(adapter) : null,
        legacy
      ]
        .filter(Boolean)
        .join(' · '),
      tone: machine ? undefined : 'muted'
    })
    if (requested) {
      rows.push({
        key: 'requested',
        label: t('roan.requestedModel', 'Requested model'),
        value: requested
      })
    }
    if (measured) {
      rows.push({
        key: 'actual',
        label: t('roan.actualModel', 'Actual model'),
        value: measured
      })
    }
    rows.push({
      key: 'source',
      label: legacy
        ? t('roan.recordSource', 'Record source')
        : t('roan.modelSource', 'Model source'),
      value: source,
      tone: source === t('roan.reportedByExecutor', 'Reported by executor') ? undefined : 'muted'
    })
  }

  const tokens = tokenText(detail)
  if (tokens) {
    rows.push(tokens)
  }
  const usd = usdText(detail)
  if (usd) {
    rows.push(usd)
  }

  const handoffs = list<Record<string, unknown>>(detail.receipts).filter(
    (r) => r.type === 'handoff'
  )
  const last = handoffs.at(-1)
  const code = str(detail.handoff_reason) ?? (last ? str(last.reason) : null)
  if (code || last) {
    const why =
      (code && HANDOFF_TEXT[code]) ??
      (last ? serverText(last, 'message') || null : null) ??
      t('roan.reasonNotProvided', 'Reason not provided')
    const route =
      last && (str(last.to_adapter) || str(last.from_adapter))
        ? t('roan.handoffRoute', ' ({{from}} → {{to}})', {
            from: adapterLabel(str(last.from_adapter)),
            to: adapterLabel(str(last.to_adapter))
          })
        : ''
    rows.push({
      key: 'handoff',
      label: t('roan.handoff', 'Handoff'),
      value:
        why +
        route +
        (handoffs.length > 1
          ? t('roan.total605', ' · Total {{value0}}', {
              value0: uiNumberFormat().format(handoffs.length)
            })
          : ''),
      tone: 'warn'
    })
  }

  const restore: string[] = []
  if (str(detail.continued_from)) {
    restore.push(
      t('roan.continuedFrom', 'Continued from {{value0}}', {
        value0: detail.continued_from
      })
    )
  }
  const cp = checkpointOf(detail.stops)
  if (cp) {
    restore.push(
      t('roan.checkpoint', 'Checkpoint {{value0}} ({{value1}})', {
        value0: String(cp.commit_sha).slice(0, 7),
        value1: cp.published ? t('roan.pushed', 'Pushed') : t('roan.notPushed', 'Not pushed')
      })
    )
  }
  if (restore.length > 0) {
    rows.push({
      key: 'restore',
      label: t('roan.contextRecovery', 'Context recovery'),
      value: restore.join(' · ')
    })
  }
  return rows
}
