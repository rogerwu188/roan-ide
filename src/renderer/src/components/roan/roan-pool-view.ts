/**
 * 算力池与任务详情的只读整理：只读调度中心已返回的字段，不推断、不补算。
 *
 * 字段来源（服务端 server/app.py、queue_view.py、token_usage.py、run_models.py、continuation.py）：
 * - GET /v1/workers：status（online / offline / revoked）、host、adapters、usage[]（health / health_label /
 *   usable / blocked / recovery_label）、executor_capacity[]（adapter / total / free / available / reason /
 *   status_label / recovery_label）、slots[]（旧服务端兜底）。同一台机器（host）上的多个 worker 共用工位。
 * - GET /v1/tasks/{id}：queue_reason / queue_reason_text / queue_position / queue_note / wait_reason（排队中）、
 *   handoff_reason、exec_model、token_usage、continued_from、stops、receipts（type=handoff）。
 * 本地类型只在此处扩展，不改共享类型与协议。
 */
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

/** ok 可接单；busy 工位已占满；quota 额度耗尽；auth 认证失败；offline 机器离线；
 *  down 服务端给出的其他不可用原因；unknown 不可用但原因未返回；absent 未接入（未安装或未上报）。 */
export type ExecutorKind = 'ok' | 'busy' | 'quota' | 'auth' | 'offline' | 'down' | 'unknown' | 'absent'

export type ExecutorState = {
  adapter: PoolAdapter
  kind: ExecutorKind
  /** 服务端原文标签（status_label / health_label），没有时为本地固定文案。 */
  label: string
  /** 仅额度耗尽时：服务端 recovery_label 原文（「预计 … UTC 恢复」或「恢复时间未知」）。 */
  recovery: string | null
  free: number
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
  ok: '可用',
  busy: '暂忙',
  quota: '额度耗尽',
  auth: '认证失败',
  offline: '离线',
  down: '不可用',
  unknown: '不可用（原因未知）',
  absent: '未接入'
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
  const free = cap ? count(cap.free) : slot ? Math.max(0, count(slot.slots) - count(slot.running)) : 0
  const base = { adapter, free, total }

  if (!listed && !cap && !usage) {
    return { ...base, kind: 'absent', label: '未接入', recovery: null }
  }
  const label = str(cap?.status_label) ?? str(usage?.health_label)
  const health = str(usage?.health)
  if (!online) {
    return { ...base, kind: 'offline', label: label && classify(label, null) === 'offline' ? label : '离线', recovery: null }
  }
  const kind = classify(label, health)
  if (kind === 'absent') {
    return { ...base, kind, label: label ?? '未安装', recovery: null }
  }
  // executor_capacity.reason 非空即服务端判定此刻不能接单；旧服务端只看 usage.blocked / usable
  const blocked = cap ? Boolean(str(cap.reason)) : Boolean(usage?.blocked) || usage?.usable === false
  if (kind === 'quota') {
    const recovery = str(cap?.recovery_label) ?? str(usage?.recovery_label) ?? '恢复时间未知'
    return { ...base, kind, label: label ?? QUOTA_LABEL, recovery }
  }
  if (kind === 'auth' || kind === 'offline') {
    return { ...base, kind, label: label ?? KIND_TEXT[kind], recovery: null }
  }
  if (total === 0 && !blocked) {
    return { ...base, kind: 'down', label: label ?? '无工位', recovery: null }
  }
  if (blocked) {
    return label && label !== '可用'
      ? { ...base, kind: 'down', label, recovery: null }
      : { ...base, kind: 'unknown', label: KIND_TEXT.unknown, recovery: null }
  }
  if (total > 0 && free === 0) {
    return { ...base, kind: 'busy', label: label ?? '暂忙', recovery: null }
  }
  return { ...base, kind: 'ok', label: label ?? '可用', recovery: null }
}

export type AdapterSummary = {
  adapter: PoolAdapter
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

/** 按机器（host）合并：revoked 的 worker 不计；在线 = 该机器任一 worker 在线。 */
export function summarizePool(workers: RoanWorker[]): PoolSummary {
  const hosts = new Map<string, RoanWorker[]>()
  for (const w of workers) {
    if (w.status === 'revoked') {
      continue
    }
    const key = w.host || w.id
    hosts.set(key, [...(hosts.get(key) ?? []), w])
  }
  const adapters: AdapterSummary[] = POOL_ADAPTERS.map((adapter) => ({
    adapter,
    idle: 0,
    total: 0,
    machines: {},
    recoveries: []
  }))
  let online = 0
  for (const group of hosts.values()) {
    const live = group.filter((w) => w.status === 'online')
    if (live.length === 0) {
      continue
    }
    online += 1
    for (const summary of adapters) {
      // 机器级数字：取第一个已上报该执行器的在线 worker，避免同机多 worker 重复计数
      const states = live.map((w) => executorState(w, summary.adapter))
      const state = states.find((s) => s.kind !== 'absent') ?? states[0]
      summary.machines[state.kind] = (summary.machines[state.kind] ?? 0) + 1
      if (state.kind === 'absent') {
        continue
      }
      summary.total += state.total
      if (state.kind === 'ok') {
        summary.idle += state.free
      }
      if (state.kind === 'quota' && state.recovery && !summary.recoveries.includes(state.recovery)) {
        summary.recoveries.push(state.recovery)
      }
    }
  }
  return {
    machinesOnline: online,
    machinesTotal: hosts.size,
    idle: adapters.reduce((n, a) => n + a.idle, 0),
    total: adapters.reduce((n, a) => n + a.total, 0),
    adapters
  }
}

// ---------------------------------------------------------------- 任务详情

/** handoff_reason 代码 → 短文案（按服务端 continuation.REASONS 缩写）。 */
export const HANDOFF_TEXT: Record<string, string> = {
  unbound: '前序未建立会话，按原基线继续',
  unclaimed: '前序轮次未被领取即取消，从原基线开始',
  checkpoint: '有未推送检查点，限持有机恢复',
  offline: '原机器离线',
  quota: '原执行器额度用尽',
  unavailable: '原执行器不可用',
  busy: '原会话排队已满15分钟',
  unpolled: '原会话工位在线但未领取',
  requested: '按指定执行器接续'
}

export type InsightRow = { key: string; label: string; value: string; tone?: 'warn' | 'muted' }

type ExecModel = {
  state?: string
  models?: unknown
  adapter?: string | null
}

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

export function formatTokens(v: number): string {
  if (v >= 1e6) {
    return (v / 1e6).toFixed(2).replace(/\.?0+$/, '') + 'M'
  }
  if (v >= 1e4) {
    return (v / 1e3).toFixed(1).replace(/\.0$/, '') + 'K'
  }
  return String(v)
}

const UNFINISHED = new Set(['queued', 'leased', 'running'])

function tokenText(detail: RoanTaskDetail): InsightRow | null {
  const u = detail.token_usage as TokenUsage | null | undefined
  if (!u || typeof u !== 'object') {
    return detail.kind === 'inbox' ? null : { key: 'tokens', label: 'Token', value: '未返回', tone: 'muted' }
  }
  if (u.state === 'pending') {
    return {
      key: 'tokens',
      label: 'Token',
      value: UNFINISHED.has(String(detail.status)) ? '结束后统计' : '未上报',
      tone: 'muted'
    }
  }
  if (u.state === 'unreported') {
    return { key: 'tokens', label: 'Token', value: '未上报', tone: 'muted' }
  }
  const n = (v: unknown): string => (num(v) == null ? '未上报' : formatTokens(num(v) as number))
  const parts = [`输入 ${n(u.input_tokens)}`, `输出 ${n(u.output_tokens)}`, `缓存读 ${n(u.cache_read_tokens)}`]
  if (num(u.cache_write_tokens) != null) {
    parts.push(`缓存写 ${n(u.cache_write_tokens)}`)
  }
  const rate = num(u.cache_hit_rate)
  parts.push(`命中 ${rate == null ? '未上报' : (rate * 100).toFixed(1).replace(/\.0$/, '') + '%'}`)
  if (num(u.input_tokens) == null && num(u.output_tokens) == null && num(u.total_tokens) != null) {
    parts.unshift(`合计 ${n(u.total_tokens)}`)
  }
  if (u.state === 'partial') {
    parts.push('部分统计' + (str(u.note) ? `：${u.note}` : ''))
  }
  return { key: 'tokens', label: 'Token', value: parts.join(' · '), tone: u.state === 'partial' ? 'warn' : undefined }
}

const usdFormat = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 6 })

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
    return { key: 'usd', label: '美元估算', value: '服务端未报价', tone: 'muted' }
  }
  const usd = raw && typeof raw === 'object' ? (raw as { total?: unknown; missing?: unknown }) : null
  const total = usd ? usd.total : raw
  const missing = usd ? count(usd.missing) : 0
  const amount = num(total)
  if (amount == null || amount < 0) {
    return {
      key: 'usd',
      label: '美元估算',
      value: '缺报' + (missing ? `（${missing} 条未计价）` : ''),
      tone: 'warn'
    }
  }
  const text = amount > 0 && amount < 0.000001 ? '<0.000001' : usdFormat.format(amount)
  return {
    key: 'usd',
    label: '美元估算',
    value: `USD ${text}` + (missing ? `（另有 ${missing} 条未计价）` : ''),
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
export function taskInsight(detail: RoanTaskDetail): InsightRow[] {
  const rows: InsightRow[] = []
  const status = String(detail.status ?? '')

  if (status === 'queued') {
    const reason =
      str(detail.queue_reason_text) ?? str(detail.queue_reason) ?? str(detail.wait_reason) ?? null
    rows.push({ key: 'queue', label: '排队原因', value: reason ?? '服务端未返回', tone: reason ? 'warn' : 'muted' })
    const position = num(detail.queue_position)
    const note = str(detail.queue_note)
    rows.push({
      key: 'position',
      label: '排队位置',
      value: (position != null ? `第 ${position} 位` : '位次暂不可用') + (note ? ` · ${note}` : ''),
      tone: position != null ? undefined : 'muted'
    })
  }

  if (detail.kind !== 'inbox') {
    const machine = str(detail.worker_label) ?? str(detail.worker_id)
    const x = (detail.exec_model ?? null) as ExecModel | null
    const models = x && Array.isArray(x.models) ? x.models.filter((m): m is string => typeof m === 'string') : []
    const adapter = (x && str(x.adapter)) ?? str(detail.adapter)
    let model: string
    let source: string
    if (!x) {
      model = status === 'queued' ? '待分配' : '未返回'
      source = '服务端未返回'
    } else if (x.state === 'pending') {
      model = '待分配'
      source = '待分配'
    } else if (models.length > 0) {
      model = models.join('、')
      source = '执行器上报'
    } else {
      model = '未上报'
      source = '执行器未上报'
    }
    rows.push({
      key: 'exec',
      label: '实际执行',
      value: [machine ?? (status === 'queued' ? '待分配' : '未分配'), adapter ? adapterLabel(adapter) : null, model]
        .filter(Boolean)
        .join(' · '),
      tone: machine ? undefined : 'muted'
    })
    rows.push({ key: 'source', label: '模型来源', value: source, tone: source === '执行器上报' ? undefined : 'muted' })
  }

  const tokens = tokenText(detail)
  if (tokens) {
    rows.push(tokens)
  }
  const usd = usdText(detail)
  if (usd) {
    rows.push(usd)
  }

  const handoffs = list<Record<string, unknown>>(detail.receipts).filter((r) => r.type === 'handoff')
  const last = handoffs[handoffs.length - 1]
  const code = str(detail.handoff_reason) ?? (last ? str(last.reason) : null)
  if (code || last) {
    const why = (code && HANDOFF_TEXT[code]) ?? (last ? str(last.message) : null) ?? code ?? '原因未返回'
    const route =
      last && (str(last.to_adapter) || str(last.from_adapter))
        ? `（${adapterLabel(str(last.from_adapter))} → ${adapterLabel(str(last.to_adapter))}）`
        : ''
    rows.push({
      key: 'handoff',
      label: '转交',
      value: why + route + (handoffs.length > 1 ? ` · 共 ${handoffs.length} 次` : ''),
      tone: 'warn'
    })
  }

  const restore: string[] = []
  if (str(detail.continued_from)) {
    restore.push(`接续自 ${detail.continued_from}`)
  }
  const cp = checkpointOf(detail.stops)
  if (cp) {
    restore.push(`检查点 ${String(cp.commit_sha).slice(0, 7)}（${cp.published ? '已推送' : '未推送'}）`)
  }
  if (restore.length > 0) {
    rows.push({ key: 'restore', label: '上下文恢复', value: restore.join(' · ') })
  }
  return rows
}
