import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import { translate } from '@/i18n/i18n'
import { repositoryId } from '../../../../shared/roan/task-repository'
import type { RoanRepoInfo, RoanSubmitInput, RoanSubmitResult } from '../../../../shared/roan/types'
import {
  linkedRepositories,
  matchPoolProject,
  workspaceRepository,
  type PoolEntry
} from './pool-workspace'
import { readWorkspaceResult } from '../../../../shared/roan/workspace-result'
import { ChatDraft, type ChatApi } from './project-chat'
import { getRoanAuthState } from './roan-auth-state'
import {
  ROAN_PROJECT_NAME_MAX,
  getRoanProjectState,
  linkRoanRepository,
  projectOptionLabel,
  projectOptionValue,
  refreshRoanProjects
} from './roan-project-state'
import {
  type PoolTab,
  type PoolChat,
  CHAT_KEY,
  results,
  applying,
  NO_RESULT,
  readSaved,
  save,
  tabKey,
  resultKey,
  currentOwner,
  getPoolChat,
  update,
  applyPoolResult
} from './pool-chat-state'
export {
  type PoolTab,
  type PoolChat,
  type PoolChatState,
  type PoolResultState,
  getPoolChat,
  usePoolChatState,
  usePoolResult,
  refreshPoolTask,
  stopPoolTask,
  applyPoolResult,
  poolTaskActive,
  poolResultPending
} from './pool-chat-state'

type PoolWorkspaceInput = NonNullable<RoanSubmitInput['workspace']>
const PROJECT_KEY = 'roan.pool-project.v1.'
// A send whose answer was lost is repeated as it was, so the server can recognise it.
const unconfirmed = new Map<
  string,
  { draft: ChatDraft; signature: string; workspace: PoolWorkspaceInput }
>()

/** The local name as the server accepts it: no slashes or line breaks, at most 32 characters. */
export function poolProjectName(name: string, attempt = 1): string {
  const suffix = attempt > 1 ? ` ${attempt}` : ''
  const clean = name.replace(/[/\\\0\r\n\s]+/g, ' ').trim() || 'project'
  return (
    Array.from(clean)
      .slice(0, ROAN_PROJECT_NAME_MAX - suffix.length)
      .join('')
      .trim() + suffix
  )
}

type LocalProject = { key: string; name: string; path: string }

async function createPoolProject(
  name: string,
  owner: string
): Promise<{ project?: string; error?: string }> {
  const { projects } = getRoanProjectState()
  const taken = new Set(projects.flatMap((p) => [projectOptionLabel(p), projectOptionValue(p)]))
  // A project that only shares the name may be someone else's, so it is never reused.
  for (let attempt = 1; attempt <= 20; attempt++) {
    const candidate = poolProjectName(name, attempt)
    if (taken.has(candidate)) {
      continue
    }
    if (!currentOwner(owner)) {
      return {}
    }
    const res = await window.api.roan.createProject(candidate)
    if (res.ok && res.project) {
      return { project: projectOptionValue(res.project) }
    }
    if (res.errorCode !== 'PROJECT_EXISTS') {
      return { error: res.errorMsg }
    }
  }
  return {}
}

async function resolvePoolProject(
  owner: string,
  local: LocalProject,
  chat: PoolChat | undefined
): Promise<{ project: string; repo?: string } | { error: string }> {
  await refreshRoanProjects()
  const { projects, error } = getRoanProjectState()
  if (error) {
    return { error }
  }
  const info: RoanRepoInfo = await window.api.roan.repoInfo(local.path)
  const exists = (value: string | undefined): value is string =>
    !!value && projects.some((p) => projectOptionValue(p) === value)
  const savedKey = `${PROJECT_KEY}${JSON.stringify([owner, local.key])}`
  const matched = matchPoolProject(projects, info)
  const saved = readSaved<string>(savedKey)
  let project = [chat?.project, matched && projectOptionValue(matched), saved].find(exists)
  if (!project) {
    const created = await createPoolProject(local.name, owner)
    if (!created.project || !currentOwner(owner)) {
      return {
        error: created.error || translate('roan.couldntCreateProject', 'Couldn’t create project')
      }
    }
    project = created.project
    save(savedKey, project)
    const remote = workspaceRepository(info)
    // Without the link the whole history is sent, so a failure here doesn't stop the message.
    await (remote ? linkRoanRepository(project, remote) : refreshRoanProjects())
  }
  const option = getRoanProjectState().projects.find((p) => projectOptionValue(p) === project)
  const id = repositoryId(workspaceRepository(info))
  const repo = id ? linkedRepositories(option).find((r) => repositoryId(r) === id) : undefined
  return { project, repo }
}

export type PoolSend = {
  scope: PoolTab
  local: LocalProject
  adapter?: RoanSubmitInput['adapter']
  /** Reads the composer's unsent message; earlier messages go along only with the first one. */
  handoff: (withHistory: boolean) => Promise<PoolEntry>
}

/** Sends one message. Returns why it was not sent, or null. */
export async function sendToPool(input: PoolSend): Promise<string | null> {
  const { scope } = input
  if (!currentOwner(scope.owner)) {
    return translate('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
  }
  if (getPoolChat(scope).sending) {
    return translate('roan.sending548', 'Sending…')
  }
  update(scope, { sending: true, quotaRefusal: undefined })
  try {
    return await deliver(input)
  } catch {
    return translate(
      'roan.lostConnectionToROANOSTryAgainLater',
      'Lost connection to ROAN OS. Try again later.'
    )
  } finally {
    update(scope, { sending: false })
  }
}

async function deliver({ scope, local, adapter, handoff }: PoolSend): Promise<string | null> {
  const { owner } = scope
  const failed = translate('roan.accountChangedReopenTheTask', 'Account changed. Reopen the task.')
  if (!owner) {
    return translate(
      'roan.cantVerifyTheCurrentAccountRightNow',
      'Can’t verify the current account right now'
    )
  }
  const current = () => getRoanAuthState().status?.reviewOwner === owner
  const state = getPoolChat(scope)
  const chat = state.chat?.owner === owner ? state.chat : undefined
  let parent = chat && !state.closed ? chat.taskId : null
  if (parent) {
    // The next snapshot replaces the pool's copy, so it must include what the last reply changed.
    if (state.task && readWorkspaceResult(state.task)?.state === 'delivered') {
      const scopeOfChat = { expectedOwner: owner, project: chat!.project }
      const key = resultKey(owner, parent)
      await applying.get(key)
      if (!results.get(key)?.applied) {
        await applyPoolResult(scopeOfChat, parent, local.path, false)
      }
      const { error, gone } = results.get(key) ?? NO_RESULT
      if (error && !gone) {
        return error
      }
    }
  }
  const checked = await window.api.roan.checkWorkspace({
    expectedOwner: owner,
    worktreePath: local.path
  })
  if (!checked.ok) {
    return checked.errorMsg || failed
  }
  let entry: PoolEntry
  try {
    entry = await handoff(!chat)
  } catch {
    return translate(
      'roan.poolTransferFailed',
      'Couldn’t copy the conversation. Check the attachments and try again. The original draft is unchanged.'
    )
  }
  if (!current()) {
    return failed
  }
  const target = await resolvePoolProject(owner, local, parent ? chat : undefined)
  if ('error' in target) {
    return target.error
  }
  if (!current()) {
    return failed
  }
  const { project, repo } = target
  if (project !== chat?.project) {
    parent = null
  }
  const signature = JSON.stringify([
    owner,
    project,
    parent,
    entry.prompt,
    (entry.files ?? []).map((file) => [file.name, file.size])
  ])
  const key = tabKey(scope)
  let ready = unconfirmed.get(key)
  if (ready?.signature !== signature) {
    const draft = new ChatDraft({ expectedOwner: owner, project }, parent)
    draft.stage(entry)
    if (entry.files?.length) {
      await draft.upload(window.api.roan, [], current)
      if (draft.snapshot().error) {
        return draft.snapshot().error
      }
    }
    const prepared = await window.api.roan.prepareWorkspace({
      expectedOwner: owner,
      project,
      worktreePath: local.path,
      repo,
      draftId: draft.uploadDraftId()
    })
    if (!prepared.ok || !prepared.workspace) {
      return prepared.errorMsg || failed
    }
    ready = { draft, signature, workspace: prepared.workspace }
  }
  const { draft, workspace } = ready
  let answer: RoanSubmitResult | undefined
  const api: ChatApi = {
    ...window.api.roan,
    submitTask: async (request) => (answer = await window.api.roan.submitTask(request))
  }
  const task = await draft.send(api, createNonSecureContextUuid, { adapter, workspace }, current)
  if (!task) {
    if (
      !answer ||
      answer.ok ||
      answer.errorCode === 'NETWORK_ERROR' ||
      (answer.status ?? 0) >= 500
    ) {
      unconfirmed.set(key, ready)
    } else {
      unconfirmed.delete(key)
    }
    const { error, blockedTurn, quotaRefusal } = draft.snapshot()
    if (quotaRefusal && current()) {
      update(scope, { quotaRefusal })
    }
    if (blockedTurn) {
      update(scope, { closed: true })
    }
    return error || failed
  }
  unconfirmed.delete(key)
  const next = { owner, project, taskId: task.id }
  save(CHAT_KEY + key, next)
  update(scope, { chat: next, task, loadFailed: false, closed: false })
  return null
}
