import { memberQuotaWait, serverText } from './server-text'
import { translate } from '@/i18n/i18n'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { parseRoanTimestamp } from '../../../../shared/roan/utc-time'

type Fact = {
  source?: string
  at?: string
  executor_lease?: number
  model?: unknown
  reasoning_effort?: unknown
}

type ExecModel = {
  adapter?: unknown
  state?: string
  current?: number | null
  models?: unknown
  requested?: Fact[]
  reported?: Fact[]
  confirmation?: string
  effort_state?: string
}

const completions = new Set([
  'turn.completed',
  'turn.completed.response',
  'response.completed.response'
])
const efforts = new Set([
  'none',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'ultra',
  'max',
  'persistent'
])

function validFact(fact?: Fact): fact is Fact & { at: string; executor_lease: number } {
  return Boolean(
    fact &&
    Number.isSafeInteger(fact.executor_lease) &&
    Number(fact.executor_lease) > 0 &&
    typeof fact.at === 'string' &&
    Number.isFinite(parseRoanTimestamp(fact.at))
  )
}

function model(value: unknown): string | undefined {
  return typeof value === 'string' &&
    value.length <= 80 &&
    /^[A-Za-z0-9][A-Za-z0-9._-]*(?:\/[A-Za-z0-9][A-Za-z0-9._-]*)?$/.test(value) &&
    !/^(sk[-_]|ghp_|github_pat_)/i.test(value)
    ? value
    : undefined
}

function effort(value: unknown): string | undefined {
  return typeof value === 'string' && efforts.has(value) ? value : undefined
}

function modelText(name?: string, strength?: string, prefix = ''): string {
  return [
    name,
    strength &&
      (prefix || !name
        ? translate('roan.reasoningEffort', '{{value0}}Reasoning effort {{value1}}', {
            value0: prefix,
            value1: strength
          })
        : strength)
  ]
    .filter(Boolean)
    .join(' · ')
}

function progress(task: RoanTaskDetail): string {
  const quotaWait = memberQuotaWait(task)
  if (quotaWait) {
    return quotaWait
  }
  if (task.finishing || ['succeeded', 'failed', 'cancelled'].includes(task.status)) {
    return translate('roan.notReported', 'Not reported')
  }
  const stage = serverText(task, 'stage').trim()
  if (stage || task.status === 'leased') {
    const step = stage.replace(/^(?:备料中|正在准备)(?:[：:]\s*|（(.*)）$|$)/, '$1')
    return step
      ? translate('roan.preparing', 'Preparing ({{value0}})', { value0: step })
      : translate('roan.preparing508', 'Preparing')
  }
  return task.status === 'queued'
    ? translate('roan.queued', 'Queued')
    : translate('roan.running', 'Running')
}

export function taskModels(task: RoanTaskDetail): {
  adapter?: string
  legacy: string
  requested: string
  measured: string
  confirmed: boolean
  summary: string
} {
  const x = task.exec_model as ExecModel | null | undefined
  const adapter = task.adapter || (typeof x?.adapter === 'string' ? x.adapter : undefined)
  const current =
    task.status !== 'queued' &&
    task.status !== 'leased' &&
    x?.state !== 'pending' &&
    (x?.current === undefined ||
      (typeof x.current === 'number' && Number.isSafeInteger(x.current) && x.current >= 0)) &&
    (!x?.adapter || x.adapter === adapter)
  const codex = current && adapter === 'codex' ? x : undefined
  const requests = Array.isArray(codex?.requested) ? codex.requested : []
  // worker.launch is the actual CLI request. A turn.started intent is a separate, weaker source.
  const request = requests.find((r) => r?.source === 'worker.launch') ?? requests.at(-1)
  const asked =
    validFact(request) && (request.source === 'worker.launch' || request.source === 'turn.started')
      ? request
      : undefined

  // confirmation describes only the last event of the current lease, including partial reports.
  const last = Array.isArray(codex?.reported) ? codex.reported.at(-1) : undefined
  const report =
    validFact(last) &&
    completions.has(last.source ?? '') &&
    (!asked || asked.executor_lease === last.executor_lease)
      ? last
      : undefined
  const actual = codex?.confirmation === 'reported' ? model(report?.model) : undefined
  const effortOnly =
    codex?.confirmation === 'unreported' &&
    codex.effort_state === 'reported' &&
    report?.model == null
  const strength =
    (actual || effortOnly) && codex?.effort_state !== 'unreported'
      ? effort(report?.reasoning_effort)
      : undefined

  // Claude/Gemini expose names (possibly initialization or usage), without Codex confirmation.
  const legacy =
    current &&
    (adapter === 'claude_code' || adapter === 'gemini') &&
    x?.state === 'reported' &&
    Array.isArray(x.models)
      ? x.models.filter((m) => typeof m === 'string' && m.trim()).join('、')
      : ''
  const requestedModel = model(asked?.model)
  const requestedEffort = effort(asked?.reasoning_effort)
  const intent =
    asked?.source === 'turn.started' && (requestedModel || requestedEffort)
      ? translate('roan.turnPreference', '(turn preference)')
      : ''
  const requested =
    modelText(requestedModel, requestedEffort, translate('roan.requested', 'Requested')) + intent
  const measured = modelText(actual, strength, translate('roan.actual', 'Actual'))
  const mismatch =
    (requestedModel && actual && requestedModel !== actual) ||
    (requestedEffort && strength && requestedEffort !== strength)
  const summary = mismatch
    ? translate('roan.requestedActual', 'Requested {{value0}}{{value1}} · Actual {{value2}}', {
        value0: modelText(requestedModel, requestedEffort),
        value1: intent,
        value2: modelText(actual, strength)
      })
    : legacy ||
      modelText(actual, strength) ||
      modelText(requestedModel, requestedEffort) + intent ||
      progress(task)
  return { adapter, legacy, requested, measured, confirmed: Boolean(actual), summary }
}
