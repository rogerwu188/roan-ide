import { translate } from '@/i18n/i18n'
import {
  initialInputCount,
  inputAvailability,
  isRecoveryRecord,
  ownRun,
  restoreFailure,
  sourceAttachmentIds,
  turnInputs
} from '../../../../shared/roan/restore-turn'
import { repositoryId, taskRepositoryFields } from '../../../../shared/roan/task-repository'
import type { RoanApi, RoanTaskDetail } from '../../../../shared/roan/types'
import { linkedRepositories, type PoolHistoryMessage } from './pool-workspace'
import type { Scope } from './project-chat'
import { historicalOutputs, type HistoricalOutputs } from './recovery-outputs'

type RecoveryApi = Pick<RoanApi, 'getAuthStatus' | 'listProjects' | 'getTask' | 'copyChatInput'>
type Identity = Scope & { site: string; name: string; taskId: string }
export type Checkout = { repo?: string; baseRef?: string }

export type Recovery = Identity &
  HistoricalOutputs & {
    repos: string[]
    original: Checkout
    checkout: Checkout
    sourceIds: string[]
    inputCount: number | null
    continuedFrom: string
    originalPrompt: string
    contextIds: string[]
    context: PoolHistoryMessage[]
  }

export type DraftItem = {
  name: string
  file?: File
  id?: string
  copyId?: string
  issue?: 'bound' | 'expired' | 'missing' | 'unknown'
  context?: boolean
}

function validBase(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    /^\w[\w./-]{0,254}$/.test(value) &&
    !value.includes('..') &&
    !value.endsWith('.') &&
    value.split('/').every((part) => part && !part.startsWith('.') && !part.endsWith('.lock'))
  )
}

function originalCheckout(task: RoanTaskDetail, repos: string[]): Checkout {
  const raw = typeof task.repo === 'string' ? task.repo : ''
  const id = raw && taskRepositoryFields({ prompt: '', repo: raw }) && repositoryId(raw)
  const matching = id ? repos.filter((repo) => repositoryId(repo) === id) : []
  if (matching.length !== 1) {
    return {}
  }
  return { repo: matching[0], baseRef: validBase(task.base_ref) ? task.base_ref : undefined }
}

export function checkoutReady({ checkout: { repo, baseRef }, repos }: Recovery) {
  if (repo === '') {
    return !repos.length
  }
  return !!repo && repos.includes(repo) && (baseRef === '' || validBase(baseRef))
}

async function verifiedProject(api: RecoveryApi, source: Identity, current: () => boolean) {
  const { expectedOwner, project, name, site } = source
  if (!expectedOwner || !project || !site || !current()) {
    throw new Error('Missing recovery identity')
  }
  const auth = await api.getAuthStatus()
  if (
    !current() ||
    !auth.configured ||
    auth.errorCode ||
    auth.reviewOwner !== expectedOwner ||
    !auth.me ||
    (auth.me.name?.trim() ?? '') !== name ||
    auth.baseUrl !== site
  ) {
    throw new Error('Account or site changed')
  }
  const list = await api.listProjects()
  if (!current() || !list.ok || !Array.isArray(list.projects)) {
    throw new Error('Project access unavailable')
  }
  const matches = list.projects.filter((p) => (p.project || p.key || p.name) === project)
  if (matches.length !== 1) {
    throw new Error('Project not uniquely authorized')
  }
  return linkedRepositories(matches[0])
}

async function verifiedTurn(api: RecoveryApi, source: Identity, current: () => boolean) {
  await verifiedProject(api, source, current)
  const { ok, task } = await api.getTask(source.taskId)
  if (
    !current() ||
    !ok ||
    !task ||
    task.id !== source.taskId ||
    !restoreFailure(task, source.project) ||
    typeof task.prompt !== 'string' ||
    !task.prompt.trim()
  ) {
    throw new Error('Unverified source task')
  }
  return task
}

const MAX_PREDECESSORS = 8

async function lastSuccess(
  api: RecoveryApi,
  task: RoanTaskDetail,
  source: Identity,
  current: () => boolean
) {
  const seen = new Set([task.id])
  let id = task.continued_from
  for (let depth = 0; depth < MAX_PREDECESSORS && id && !seen.has(id); depth++) {
    seen.add(id)
    await verifiedProject(api, source, current)
    const response = await api.getTask(id).catch(() => undefined)
    const previous = response?.task
    if (
      !current() ||
      !response?.ok ||
      !previous ||
      previous.id !== id ||
      !ownRun(previous, source.project) ||
      previous.finishing ||
      (previous.continued_from && seen.has(previous.continued_from))
    ) {
      break
    }
    if (previous.status === 'succeeded' && previous.recovery_scope?.prep_failed === false) {
      return { contextIds: [...seen], context: excerptMessages(previous), previous }
    }
    if (!restoreFailure(previous, source.project)) {
      break
    }
    id = previous.continued_from
  }
  return { contextIds: [], context: [], previous: undefined }
}

function excerptMessages(previous: RoanTaskDetail): PoolHistoryMessage[] {
  const result = previous.result
  const finalText = isRecoveryRecord(result) ? result.final_text : undefined
  const reply = typeof result === 'string' ? result : (finalText ?? previous.final_text)
  const messages: PoolHistoryMessage[] = []
  function add(role: PoolHistoryMessage['role'], value: unknown) {
    if (typeof value === 'string' && value.trim()) {
      messages.push({ role, text: value.length > 600 ? `${value.slice(0, 600)}…` : value })
    }
  }
  add('user', previous.prompt)
  add('assistant', reply)
  return messages
}

export async function prepareRecovery(
  api: RecoveryApi,
  source: Identity,
  visible: RoanTaskDetail,
  current: () => boolean,
  localFiles?: Map<string, File>
) {
  if (!restoreFailure(visible, source.project)) {
    throw new Error('Unverified visible task')
  }
  const task = await verifiedTurn(api, source, current)
  if (
    task.id !== visible.id ||
    task.continued_from !== visible.continued_from ||
    task.prompt !== visible.prompt
  ) {
    throw new Error('Task changed during recovery')
  }
  const { contextIds, context, previous } = await lastSuccess(api, task, source, current)
  const repos = await verifiedProject(api, source, current)
  const inputCount = initialInputCount(task)
  const visibleCount = initialInputCount(visible)
  const inputs = turnInputs(task)
  // A partial refresh must not silently drop a file the user saw or just submitted.
  const visibleInputs = turnInputs(visible)
  for (const file of visibleInputs) {
    if (file.id && !inputs.some((input) => input.id === file.id)) {
      inputs.push({ id: file.id, name: file.name })
    }
  }
  for (const [id, file] of localFiles ?? []) {
    if (!inputs.some((input) => input.id === id)) {
      inputs.push({ id, name: file.name })
    }
  }
  const sourceIds = [
    ...new Set([
      ...sourceAttachmentIds(task),
      ...sourceAttachmentIds(visible),
      ...(localFiles?.keys() ?? [])
    ])
  ]
  const expected = Math.max(inputCount ?? 0, visibleCount ?? 0, visibleInputs.length)
  const uncertain = inputCount === null || visibleCount === null || inputs.length > inputCount
  while (inputs.length < expected) {
    inputs.push({})
  }
  const ids = inputs.map((input) => input.id)
  const items = inputs.map((input, index): DraftItem => {
    const name =
      typeof input.name === 'string' && input.name.trim()
        ? input.name
        : translate('roan.restoreUnnamed', 'Attachment {{n}}', { n: index + 1 })
    const state = inputAvailability(input, source.site)
    const id = input.id
    if (!id || ids.indexOf(id) !== ids.lastIndexOf(id)) {
      return { name, issue: 'missing' }
    }
    if (state === 'expired' || state === 'missing') {
      return { name, issue: state }
    }
    if (uncertain) {
      return { name, issue: 'missing' }
    }
    const file = localFiles?.get(id)
    if (file && file.name === name && (input.size == null || input.size === file.size)) {
      return { name, file }
    }
    return state === 'available' && api.copyChatInput
      ? { name, copyId: id }
      : { name, issue: 'bound' }
  })
  if (uncertain) {
    items.push({
      name: translate('roan.restoreOriginalFiles', 'Original attachments'),
      issue: 'unknown'
    })
  }
  const original = originalCheckout(task, repos)
  const recovery: Recovery = {
    ...source,
    repos,
    original,
    checkout: original,
    sourceIds,
    inputCount,
    continuedFrom: task.continued_from!,
    originalPrompt: task.prompt!,
    contextIds,
    context,
    ...historicalOutputs(previous)
  }
  return { text: task.prompt!, items, recovery }
}

export async function verifyRecoveryAccess(
  api: Partial<RecoveryApi>,
  recovery: Recovery,
  withContext: boolean,
  current: () => boolean,
  phase: 'upload' | 'send'
) {
  const { getAuthStatus, listProjects, getTask } = api
  if (!getAuthStatus || !listProjects || !getTask) {
    return false
  }
  const port = { getAuthStatus, listProjects, getTask }
  const task = await verifiedTurn(port, recovery, current)
  if (
    task.continued_from !== recovery.continuedFrom ||
    task.prompt !== recovery.originalPrompt ||
    initialInputCount(task) !== recovery.inputCount ||
    turnInputs(task).some((input) => input.id && !recovery.sourceIds.includes(input.id))
  ) {
    return false
  }
  if (withContext) {
    const { context, contextIds } = await lastSuccess(port, task, recovery, current)
    if (
      !context.length ||
      JSON.stringify(contextIds) !== JSON.stringify(recovery.contextIds) ||
      JSON.stringify(context) !== JSON.stringify(recovery.context)
    ) {
      return false
    }
  }
  const repos = await verifiedProject(port, recovery, current)
  return current() && (phase !== 'send' || checkoutReady({ ...recovery, repos }))
}
