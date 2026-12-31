import { createHash } from 'node:crypto'
import { translateMain } from '../i18n/main-translate'
import { MAX_CHAT_ATTACHMENT_BYTES } from '../../shared/roan/chat-limits'
import { repositoryId } from '../../shared/roan/task-repository'
import type {
  RoanApplyWorkspaceInput,
  RoanApplyWorkspaceResult,
  RoanChatResult,
  RoanPrepareWorkspaceInput,
  RoanPrepareWorkspaceResult
} from '../../shared/roan/types'
import { WORKSPACE_BUNDLE_NAME, readWorkspaceResult } from '../../shared/roan/workspace-result'
import { resolveIdentity, stillSameOwner, uploadChatAttachment } from './roan-chat-attachments'
import { getTaskWithKey, workspaceSupport } from './roan-client'
import { readAccountSettings } from './roan-settings'
import { readRepoInfo } from './roan-git'
import {
  WorkspaceTransferError,
  appliedWorkspaceResult,
  applyWorkspaceResult,
  assertWorkspace,
  createWorkspaceBundle
} from './workspace-transfer'

const DOWNLOAD_TIMEOUT_MS = 10 * 60_000
const MAX_RESULT_BYTES = 2 * 1024 * 1024 * 1024

type Credential = { baseUrl: string; key: string }

function failure(errorCode: string, errorMsg: string) {
  return { ok: false as const, errorCode, errorMsg }
}

function applyFailed() {
  return failure(
    'WORKSPACE_APPLY_FAILED',
    translateMain(
      'roan.workspaceApplyFailed',
      'Couldn’t write the changes to your local folder. Try again.'
    )
  )
}

function transferFailure(error: unknown, maxBytes = MAX_CHAT_ATTACHMENT_BYTES) {
  const code = error instanceof WorkspaceTransferError ? error.code : ''
  // Details stay in the log. They can contain local paths.
  console.error('[roan] workspace transfer failed:', error)
  if (code === 'NOT_GIT') {
    return failure(
      'WORKSPACE_NOT_GIT',
      translateMain(
        'roan.workspaceNotGit',
        'This folder isn’t a Git repository on this computer, so its code can’t be sent.'
      )
    )
  }
  if (code === 'TOO_LARGE') {
    return failure(
      'WORKSPACE_TOO_LARGE',
      translateMain(
        'roan.workspaceTooLarge',
        'The code is larger than {{value0}} MiB. Add large files to .gitignore and send again.',
        { value0: Math.floor(maxBytes / 1024 / 1024) }
      )
    )
  }
  return code === 'SNAPSHOT_FAILED'
    ? failure(
        'WORKSPACE_SNAPSHOT_FAILED',
        translateMain('roan.workspaceSnapshotFailed', 'Couldn’t read the code in this folder.')
      )
    : applyFailed()
}

/** The largest snapshot the site takes, or why it can't take one. */
async function snapshotLimit(cred: Credential, project?: string) {
  const res = await workspaceSupport(cred, project)
  if (!res.ok && res.status !== 404) {
    return failure(
      res.errorCode || 'NETWORK_ERROR',
      (res.status > 0 && res.errorMsg) ||
        translateMain(
          'roan.lostConnectionToROANOSTryAgainLater',
          'Lost connection to ROAN OS. Try again later.'
        )
    )
  }
  const { version, max_bytes: max } = res.data ?? {}
  if (!res.ok || version !== 1) {
    return failure(
      'WORKSPACE_UNSUPPORTED',
      translateMain(
        'roan.workspaceUnsupported',
        'This ROAN OS site can’t work on local code yet. Try again after the site is updated.'
      )
    )
  }
  return {
    ok: true as const,
    maxBytes: Math.min(max && max > 0 ? max : Infinity, MAX_CHAT_ATTACHMENT_BYTES)
  }
}

/** Asked before a project is created, so an unsupported site or folder leaves nothing behind. */
export async function checkWorkspace(
  input: Pick<RoanPrepareWorkspaceInput, 'expectedOwner' | 'worktreePath'>
): Promise<RoanChatResult> {
  const who = await resolveIdentity(input?.expectedOwner)
  if (!who.ok) {
    return who
  }
  const limit = await snapshotLimit(who.cred)
  if (!limit.ok) {
    return limit
  }
  try {
    await assertWorkspace(input.worktreePath)
    return { ok: true }
  } catch (error) {
    return transferFailure(error)
  }
}

export async function prepareWorkspace(
  input: RoanPrepareWorkspaceInput
): Promise<RoanPrepareWorkspaceResult> {
  const who = await resolveIdentity(input?.expectedOwner)
  if (!who.ok) {
    return who
  }
  const limit = await snapshotLimit(who.cred, input.project)
  if (!limit.ok) {
    return limit
  }
  try {
    const info = await readRepoInfo(input.worktreePath)
    const remote = info.remoteUrl || info.repo || ''
    // Commits may be left out only when the site can fetch them from the same repository.
    const shared =
      !!input.repo &&
      !/^git:/i.test(input.repo) &&
      repositoryId(input.repo) === repositoryId(remote)
    const bundle = await createWorkspaceBundle(input.worktreePath, {
      remote: info.remoteName,
      sharedRemote: shared,
      maxBytes: limit.maxBytes
    })
    const uploaded = await uploadChatAttachment({
      expectedOwner: input.expectedOwner,
      project: input.project,
      name: WORKSPACE_BUNDLE_NAME,
      mime: 'application/octet-stream',
      bytes: bundle.bytes,
      draftId: input.draftId
    })
    if (!uploaded.ok || !uploaded.id) {
      return uploaded
    }
    return {
      ok: true,
      draftId: uploaded.draftId,
      workspace: {
        attachment_id: uploaded.id,
        head: bundle.head,
        branch: bundle.branch,
        repo: shared ? input.repo! : null
      }
    }
  } catch (error) {
    return transferFailure(error, limit.maxBytes)
  }
}

/** The file is served by the site itself, so the personal key may go along, but only to that site. */
async function download(
  cred: Credential,
  result: { downloadPath: string; size?: number; sha256: string }
): Promise<Uint8Array | 'gone' | null> {
  try {
    const url = new URL(result.downloadPath, cred.baseUrl)
    if (!result.downloadPath.startsWith('/v1/') || url.origin !== new URL(cred.baseUrl).origin) {
      return null
    }
    const res = await fetch(url, {
      headers: { Authorization: `Bearer ${cred.key}` },
      redirect: 'error',
      signal: AbortSignal.timeout(DOWNLOAD_TIMEOUT_MS)
    })
    if (!res.ok || !res.body) {
      await res.body?.cancel()
      return res.status === 404 || res.status === 410 ? 'gone' : null
    }
    const chunks: Uint8Array[] = []
    let total = 0
    for await (const chunk of res.body) {
      total += chunk.byteLength
      if (total > (result.size ?? MAX_RESULT_BYTES)) {
        return null
      }
      chunks.push(chunk)
    }
    const bytes = Buffer.concat(chunks)
    return createHash('sha256').update(bytes).digest('hex') === result.sha256 ? bytes : null
  } catch {
    return null
  }
}

/** The renderer names only the task. Commits and file come from the site's own record. */
export async function applyWorkspace(
  input: RoanApplyWorkspaceInput
): Promise<RoanApplyWorkspaceResult> {
  const who = await resolveIdentity(input?.expectedOwner)
  if (!who.ok) {
    return who
  }
  const { cred, owner } = who
  const res = await getTaskWithKey(cred, input.taskId)
  const task = res.ok && res.data?.id === input.taskId ? res.data : undefined
  const result = task?.project === input.project ? readWorkspaceResult(task) : undefined
  if (result?.state !== 'delivered') {
    return applyFailed()
  }
  const { attachmentId, base, head } = result
  try {
    const id = JSON.stringify([owner, attachmentId])
    const legacy = readAccountSettings().accounts?.some((a) => a.owner === owner && a.legacy)
    const earlier =
      (await appliedWorkspaceResult(input.worktreePath, id)) ??
      (legacy ? await appliedWorkspaceResult(input.worktreePath, attachmentId) : null)
    if (earlier) {
      return { ok: true, applied: earlier }
    }
    if (input.readOnly) {
      return { ok: true }
    }
    const bytes = await download(cred, result)
    if (bytes === 'gone') {
      return failure(
        'WORKSPACE_RESULT_GONE',
        translateMain('roan.workspaceResultFailed', 'The code changes couldn’t be brought back.')
      )
    }
    if (!bytes || !(await stillSameOwner(cred, owner))) {
      return applyFailed()
    }
    return {
      ok: true,
      applied: await applyWorkspaceResult(input.worktreePath, id, { base, head }, bytes, () =>
        stillSameOwner(cred, owner)
      )
    }
  } catch (error) {
    return transferFailure(error)
  }
}
