import type { RoanTaskDetail } from './types'

export type RoanWorkspaceResult =
  | {
      state: 'delivered'
      attachmentId: string
      base: string
      head: string
      size?: number
      sha256: string
      downloadPath: string
    }
  | { state: 'unchanged' }
  | { state: 'failed'; error: string }
  /** The task ended, but its code is still on the way. */
  | { state: 'pending' }

const ENDED = new Set(['succeeded', 'failed', 'cancelled', 'stopped'])

export function taskEnded(task: RoanTaskDetail): boolean {
  return ENDED.has(String(task.status))
}

/**
 * The code an ended task sends back, whether it succeeded or not.
 * A running task may already report a part of its changes, which a later result replaces.
 */
export function readWorkspaceResult(task: RoanTaskDetail): RoanWorkspaceResult | undefined {
  const value = task.workspace as Record<string, unknown> | null | undefined
  if (!value || typeof value !== 'object' || !taskEnded(task)) {
    return undefined
  }
  const { state, attachment_id: attachmentId, base, head, size, sha256, error } = value
  if (state === null || state === undefined) {
    return { state: 'pending' }
  }
  if (state === 'unchanged') {
    return { state }
  }
  const downloadPath = value.download_path
  if (
    state === 'delivered' &&
    typeof attachmentId === 'string' &&
    typeof base === 'string' &&
    typeof head === 'string' &&
    typeof sha256 === 'string' &&
    typeof downloadPath === 'string'
  ) {
    return {
      state,
      attachmentId,
      base,
      head,
      size: typeof size === 'number' ? size : undefined,
      sha256: sha256.toLowerCase(),
      downloadPath
    }
  }
  return { state: 'failed', error: typeof error === 'string' ? error : '' }
}

/** The name prepareWorkspace gives the uploaded snapshot. */
export const WORKSPACE_BUNDLE_NAME = 'workspace.bundle'

/** The task without the code snapshot, which travels as an attachment. */
export function withoutWorkspaceFiles(task: RoanTaskDetail): RoanTaskDetail {
  if (!Array.isArray(task.attachments)) {
    return task
  }
  return {
    ...task,
    attachments: task.attachments.filter((file) => {
      const { name, role } = (file ?? {}) as { name?: unknown; role?: unknown }
      return !(role === 'input' && name === WORKSPACE_BUNDLE_NAME)
    })
  }
}
