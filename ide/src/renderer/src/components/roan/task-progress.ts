import { i18n } from '@/i18n/i18n'
import type { Translate } from '@/i18n/use-translate'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { stripAnsiEscapeSequences } from '../../../../shared/terminal/protocol/escape/ansi-escape-sequences'
import type { RoanTask, RoanTaskEvent, RoanTaskFinishing } from '../../../../shared/roan/types'
import { parseRoanTimestamp } from '../../../../shared/roan/utc-time'
import { serverText } from './server-text'
import { statusLabel } from './task-labels'

export type Data = Record<string, unknown>

export function object(value: unknown): Data {
  return value && typeof value === 'object' ? (value as Data) : {}
}

export function records(value: unknown): Data[] {
  return Array.isArray(value) ? value.filter((v) => v && typeof v === 'object') : []
}

export function time(value: unknown): number {
  const ms =
    typeof value === 'number' ? (value < 1e12 ? value * 1000 : value) : parseRoanTimestamp(value)
  return Number.isFinite(ms) && ms > 0 && ms <= 8.64e15 ? ms : 0
}

export function isRunning(task: RoanTask): boolean {
  return task.status === 'running' || task.status === 'leased'
}

// The list and detail poll independently. Only borrow a newer update from the same attempt.
export function latestFinishing(task: RoanTask, row?: RoanTask): RoanTask['finishing'] {
  if (
    row?.id === task.id &&
    row.finishing &&
    isRunning(task) &&
    task.attempt === row.attempt &&
    (!task.finishing || time(row.finishing.at) > time(task.finishing.at))
  ) {
    return row.finishing
  }
  return task.finishing
}

const percentFormat = { style: 'percent' } as const

export function uploadPercent({ pct, done, size }: RoanTaskFinishing): string {
  const fraction =
    typeof pct === 'number'
      ? pct / 100
      : typeof done === 'number' && typeof size === 'number' && size > 0
        ? done / size
        : Number.NaN
  // The stage ends once the server confirms the files, so an upload still listed is not complete.
  return Number.isFinite(fraction)
    ? uiNumberFormat(percentFormat).format(Math.min(0.99, Math.max(0, fraction)))
    : ''
}

export function finishingLabel(finishing: RoanTask['finishing'], t: Translate): string {
  if (finishing?.stage === 'push') {
    return t('roan.runPushing', 'Work complete, pushing code')
  }
  if (finishing?.stage !== 'upload') {
    return ''
  }
  const { n, of } = finishing
  const fmt = uiNumberFormat()
  return [
    t('roan.runUploading', 'Work complete, uploading files'),
    n && of ? `${fmt.format(n)}/${fmt.format(of)}` : '',
    uploadPercent(finishing)
  ]
    .filter(Boolean)
    .join(' · ')
}

export function runStatus(status: string, t: Translate): string {
  if (status === 'running') {
    return t('roan.runActive', 'Running')
  }
  if (status === 'cancelled' || status === 'stopped') {
    return t('roan.runStopped', 'Stopped')
  }
  return statusLabel(status, t)
}

export function machineLabel(value: unknown): string {
  if (typeof value !== 'string') {
    return ''
  }
  return (
    value.match(/^(\d+#)/)?.[1] || (/^[\w .-]+$/.test(value) && !value.includes('_') ? value : '')
  )
}

export function startTime(task: RoanTask): number {
  const starts = [
    time(task.started_at),
    time(task.leased_at),
    ...records(task.run_attempts).map((a) => time(a.leased_at ?? a.started_at)),
    ...records(task.receipts)
      .filter((r) => r.type === 'started')
      .map((r) => time(r.started_at ?? r.ts))
  ].filter(Boolean)
  return starts.length ? Math.min(...starts) : 0
}

export function duration(ms: number, t: Translate): string {
  const seconds = Math.max(0, Math.floor(ms / 1000))
  const fmt = uiNumberFormat()
  const s = fmt.format(seconds % 60)
  const m = fmt.format(Math.floor(seconds / 60) % 60)
  if (seconds >= 3600) {
    return t('roan.runHours', '{{h}} h {{m}} min {{s}} s', {
      h: fmt.format(Math.floor(seconds / 3600)),
      m,
      s
    })
  }
  if (seconds >= 60) {
    return t('roan.runMinutes', '{{m}} min {{s}} s', { m, s })
  }
  return t('roan.runSeconds', '{{s}} s', { s })
}

export function since(ms: number, locale: string): string {
  const seconds = Math.max(0, Math.floor(ms / 1000))
  const fmt = new Intl.RelativeTimeFormat(locale, { style: 'short' })
  if (seconds >= 3600) {
    return fmt.format(-Math.floor(seconds / 3600), 'hour')
  }
  if (seconds >= 60) {
    return fmt.format(-Math.floor(seconds / 60), 'minute')
  }
  return fmt.format(-seconds, 'second')
}

function tests(data: Data, output: string, t: Translate): string {
  const counts = object(data.test_counts ?? data.tests ?? data)
  const clean = stripAnsiEscapeSequences(output)
  const lines = clean.split('\n')
  const result =
    lines.findLast((line) => /^\s*Tests?\s+.*\d+\s+(?:passed|failed)\b/i.test(line)) ?? clean
  const passed = counts.passed ?? counts.tests_passed ?? result.match(/(\d+)\s+passed\b/i)?.[1]
  const failed = counts.failed ?? counts.tests_failed ?? result.match(/(\d+)\s+failed\b/i)?.[1]
  if (passed == null && failed == null) {
    return ''
  }
  const numbers = [Number(passed ?? 0), Number(failed ?? 0)]
  if (!numbers.every((n) => Number.isSafeInteger(n) && n >= 0)) {
    return ''
  }
  return t('roan.runTests', 'Tests · {{passed}} passed / {{failed}} failed', {
    passed: uiNumberFormat().format(numbers[0]),
    failed: uiNumberFormat().format(numbers[1])
  })
}

export function eventAction(event: RoanTaskEvent, t: Translate): string {
  const data = object(event.payload ?? event)
  const content = records(object(data.message).content)
  const item = object(
    data.item ?? data.content_block ?? content.findLast((x) => x.type === 'tool_use')
  )
  const type = String(item.type ?? data.type ?? event.kind ?? '').toLowerCase()
  const output = String(
    item.aggregated_output ??
      data.aggregated_output ??
      data.text ??
      (typeof event.payload === 'string' ? event.payload : '')
  ).slice(-8000)
  const summary = tests(item, output, t) || tests(data, '', t)
  if (summary) {
    return summary
  }
  if (
    type === 'commit' ||
    type === 'git_commit' ||
    (data.commit_sha && data.pushed === true) ||
    (/\bgit\s+commit\b/.test(String(item.command)) && item.exit_code === 0) ||
    /^\[[^\]\n]+ [0-9a-f]{7,40}\] /im.test(output)
  ) {
    return t('roan.runCommit', 'Created a commit')
  }
  const name = String(item.name ?? data.name ?? data.tool_name ?? '').toLowerCase()
  if (type.includes('web_search') || /web_?search|google_search/.test(name)) {
    return t('roan.runSearch', 'Searching the web')
  }
  if (
    type.startsWith('command') ||
    type === 'exec_command' ||
    ['bash', 'shell', 'exec_command'].includes(name)
  ) {
    return t('roan.runCommand', 'Running a command')
  }
  if (type.includes('tool') || type === 'function_call') {
    return t('roan.runTool', 'Using a tool')
  }
  if (type === 'assistant' || type === 'agent_message') {
    return t('roan.runWriting', 'Writing a reply')
  }
  if (type === 'prep' || type === 'leased') {
    return t('roan.preparing508', 'Preparing')
  }
  if (type === 'attachment' && !data.error) {
    return t('roan.uploading', 'Uploading…')
  }
  return ''
}

function stallMessage(task: RoanTask, t: Translate): string {
  if (task.stall?.suspected !== true) {
    return ''
  }
  const label = t('roan.runStalled', 'The task may be stuck')
  const detail = i18n.language.startsWith('zh') ? serverText(task.stall, 'reason_text').trim() : ''
  if (
    !detail ||
    /^[a-z_]+$/i.test(detail) ||
    /\b(?:stdout|stderr|[A-Z]+_[A-Z_]+|task_id)\b/.test(detail)
  ) {
    return label
  }
  return detail.includes(label) ? detail : [label, detail].join(' · ')
}

export function activity(task: RoanTask, events: RoanTaskEvent[], t: Translate) {
  const start = startTime(task)
  const lease = Math.max(
    time(task.leased_at),
    start,
    ...records(task.run_attempts).map((a) => time(a.leased_at ?? a.started_at))
  )
  const reported = time(task.last_agent_output_at) || time(task.last_output_at)
  let at = reported || lease
  let action = ''
  let actionAt = 0
  for (const event of events) {
    if (['mem', 'heartbeat', 'renew', 'ping'].includes(event.kind ?? '')) {
      continue
    }
    const ts = time(event.ts)
    if (ts && ts < lease) {
      continue
    }
    if (!reported || event.kind === 'stdout' || event.kind === 'live') {
      at = Math.max(at, ts)
    }
    const label = eventAction(event, t)
    if (label && ts >= actionAt) {
      action = label
      actionAt = ts
    }
  }
  const stage = serverText(task, 'stage')
  if (!action || (actionAt && at - actionAt >= 300_000)) {
    action =
      (stage && !/^(stdout|stderr|[a-z]+_[a-z_]+)$/i.test(stage) && stage) ||
      (task.status === 'leased'
        ? t('roan.preparing508', 'Preparing')
        : t('roan.runWorking', 'Working on the task'))
  }
  return { start, at, action, stall: stallMessage(task, t) }
}
