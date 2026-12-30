import { type CopyTranslate, englishTranslate } from '../i18n/english-translate'
/** example-change：派单可选模型（GET /v1/models、POST /v1/tasks 的 model / reasoning_effort）。 */

export type RoanModelEntry =
  | string
  | { model?: string; name?: string; label?: string; display_name?: string; [key: string]: unknown }

export type RoanModelAdapter = {
  adapter: string
  label?: string
  models?: RoanModelEntry[]
  default_model?: string | null
  default_effort?: string | null
  supports_reasoning_effort?: boolean
  reasoning_efforts?: string[]
  available?: boolean
  [key: string]: unknown
}

export type RoanModelsResponse = {
  adapters?: RoanModelAdapter[]
  note?: string
  [key: string]: unknown
}

export type RoanModelOption = {
  value: string
  label: string
  adapter: string
  available: boolean
  efforts: string[]
  defaultEffort?: string
}

export type RoanModelGroup = { adapter: string; label: string; options: RoanModelOption[] }

export function taskModelText(t: CopyTranslate) {
  return {
    label: t('roan.model', 'Model'),
    auto: t('roan.autoTerminalDefault', 'Auto (terminal default)'),
    effort: t('roan.effort', 'Effort'),
    queued: t(
      'roan.noTerminalAvailableTaskWillBeQueued',
      'No terminal available. Task will be queued.'
    ),
    requestedModel: t('roan.requestedModel', 'Requested model'),
    mismatch: t(
      'roan.selectAModelThatMatchesTheExecutor',
      'Select a model that matches the executor'
    )
  } as const
}

const GROUP_LABELS: Record<string, string> = {
  claude_code: 'Claude',
  codex: 'GPT',
  gemini: 'Gemini'
}
const GROUP_ORDER = ['claude_code', 'codex', 'gemini']
const PREFIX: [string, string][] = [
  ['claude-', 'claude_code'],
  ['gpt-', 'codex'],
  ['gemini-', 'gemini']
]
// 服务端 BAD_REASONING_EFFORT 文案列出的取值；/v1/models 未给 reasoning_efforts 时用它。
const FALLBACK_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'ultra']

export function modelAdapter(model: string): string | undefined {
  const low = model.toLowerCase()
  return PREFIX.find(([p]) => low.startsWith(p))?.[1]
}

function entryValue(entry: RoanModelEntry): { value: string; label: string } | null {
  if (typeof entry === 'string') {
    const value = entry.trim()
    return value ? { value, label: value } : null
  }
  if (!entry || typeof entry !== 'object') {
    return null
  }
  const value = String(entry.model ?? entry.name ?? '').trim()
  if (!value) {
    return null
  }
  const label = String(entry.display_name ?? entry.label ?? '').trim()
  return { value, label: label || value }
}

function strings(list: unknown): string[] {
  return Array.isArray(list)
    ? list.filter((v): v is string => typeof v === 'string' && v.trim() !== '').map((v) => v.trim())
    : []
}

/** /v1/models 的返回整理成下拉分组；返回异常或为空时得到 []（下拉只剩「自动」）。 */
export function modelGroups(res: RoanModelsResponse | null | undefined): RoanModelGroup[] {
  const adapters = res && Array.isArray(res.adapters) ? res.adapters : []
  const groups: RoanModelGroup[] = []
  const seen = new Set<string>()
  for (const a of adapters) {
    if (!a || typeof a.adapter !== 'string' || !Array.isArray(a.models)) {
      continue
    }
    const takesEffort = a.supports_reasoning_effort ?? a.adapter === 'codex'
    const defaultEffort = typeof a.default_effort === 'string' ? a.default_effort : undefined
    let efforts = takesEffort ? strings(a.reasoning_efforts) : []
    if (takesEffort && efforts.length === 0) {
      efforts = [...FALLBACK_EFFORTS]
    }
    if (defaultEffort && efforts.length && !efforts.includes(defaultEffort)) {
      efforts.push(defaultEffort)
    }
    const options: RoanModelOption[] = []
    for (const entry of a.models) {
      const picked = entryValue(entry)
      if (!picked || seen.has(picked.value)) {
        continue
      }
      seen.add(picked.value)
      options.push({
        ...picked,
        adapter: a.adapter,
        available: a.available !== false,
        efforts,
        defaultEffort: efforts.length ? (defaultEffort ?? efforts[0]) : undefined
      })
    }
    if (options.length) {
      groups.push({
        adapter: a.adapter,
        label: GROUP_LABELS[a.adapter] ?? a.label ?? a.adapter,
        options
      })
    }
  }
  const rank = (adapter: string): number => {
    const i = GROUP_ORDER.indexOf(adapter)
    return i === -1 ? GROUP_ORDER.length : i
  }
  return groups.sort((x, y) => rank(x.adapter) - rank(y.adapter))
}

export function findModelOption(
  groups: RoanModelGroup[],
  value: string
): RoanModelOption | undefined {
  for (const g of groups) {
    const hit = g.options.find((o) => o.value === value)
    if (hit) {
      return hit
    }
  }
  return undefined
}

/** 上次选的模型仍在清单里就默认选它，否则退回「自动」（''）。 */
export function initialModel(groups: RoanModelGroup[], last: string | undefined): string {
  return last && findModelOption(groups, last) ? last : ''
}

/** 选中项对应的执行器与模型前缀矛盾时返回 false（不提交，免得服务端报 MODEL_ADAPTER_CONFLICT）。 */
export function modelMatchesAdapter(option: RoanModelOption | undefined): boolean {
  if (!option) {
    return true
  }
  const derived = modelAdapter(option.value)
  return !derived || derived === option.adapter
}

/** 选「自动」时不带任何字段；选了模型带 model；只有可调强度的执行器（Codex）才带 reasoningEffort。 */
export function modelSubmitFields(
  option: RoanModelOption | undefined,
  effort: string | undefined
): { model?: string; reasoningEffort?: string } {
  if (!option) {
    return {}
  }
  if (!option.efforts.length) {
    return { model: option.value }
  }
  const chosen = effort && option.efforts.includes(effort) ? effort : option.defaultEffort
  return chosen ? { model: option.value, reasoningEffort: chosen } : { model: option.value }
}

/** POST /v1/tasks 请求体里的模型字段；没有值就不出现。 */
export function taskModelBody(input: { model?: unknown; reasoningEffort?: unknown }): {
  model?: string
  reasoning_effort?: string
} {
  const out: { model?: string; reasoning_effort?: string } = {}
  const model = typeof input.model === 'string' ? input.model.trim() : ''
  const effort = typeof input.reasoningEffort === 'string' ? input.reasoningEffort.trim() : ''
  if (model) {
    out.model = model
  }
  if (effort) {
    out.reasoning_effort = effort
  }
  return out
}

function modelErrors(t: CopyTranslate) {
  const ERROR_PREFIX: Record<string, string> = {
    MODEL_ADAPTER_UNKNOWN: t(
      'roan.cantDetermineWhichExecutorSupportsThisModel',
      'Can’t determine which executor supports this model'
    ),
    MODEL_ADAPTER_CONFLICT: t('roan.modelAndExecutorDontMatch', 'Model and executor don’t match'),
    BAD_MODEL: t('roan.invalidModelName', 'Invalid model name'),
    BAD_REASONING_EFFORT: t('roan.invalidReasoningEffort', 'Invalid reasoning effort'),
    MODEL_UNAVAILABLE: t('roan.selectedModelUnavailable', 'Selected model unavailable')
  }
  return ERROR_PREFIX
}

export function modelErrorText(
  code: string | undefined,
  msg: string | undefined,
  t: CopyTranslate = englishTranslate
): string | undefined {
  const prefix = code ? modelErrors(t)[code] : undefined
  if (!prefix) {
    return undefined
  }
  const reason = msg?.trim()
  return reason && reason !== prefix
    ? t('roan.modelErrorWithReason', '{{prefix}}: {{reason}}', { prefix, reason })
    : prefix
}

/** 建单返回里的 model_note / reasoning_effort_note。 */
export function submitNotes(
  task: Record<string, unknown> | undefined,
  read: (data: Record<string, unknown>, key: string) => unknown = (data, key) => data[key]
): string[] {
  if (!task) {
    return []
  }
  return [read(task, 'model_note'), read(task, 'reasoning_effort_note')].filter(
    (v): v is string => typeof v === 'string' && v.trim() !== ''
  )
}

/** 任务详情「请求模型」：task_model（有强度时带上）；没有指定模型时返回 undefined。 */
export function requestedModelText(task: Record<string, unknown>): string | undefined {
  const model = typeof task.task_model === 'string' ? task.task_model.trim() : ''
  if (!model) {
    return undefined
  }
  const effort = typeof task.task_effort === 'string' ? task.task_effort.trim() : ''
  return effort ? `${model} · ${effort}` : model
}
