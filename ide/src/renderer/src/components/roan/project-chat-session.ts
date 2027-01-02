import { translate } from '@/i18n/i18n'
import type { Outcome } from './execution-target'
import type { PoolEntry } from './pool-workspace'
import type { Scope, ChatDraft, ChatApi } from './project-chat'
import {
  type DraftItem as Item,
  type Recovery,
  verifyRecoveryAccess
} from './project-chat-recovery'
import type { RoanApi, RoanProjectOption } from '../../../../shared/roan/types'
// One recent continuation per workbench, including pasted images without a signed download.
type Recent = Scope & { taskId: string; files: Map<string, File> }
export const recent = new WeakMap<Map<string, ChatDraft>, Recent>()
export type Snapshot = {
  text: string
  history?: PoolEntry['history']
  items: Item[]
  busy: string
  recovery?: Recovery
  transferred?: boolean
  uncertain?: boolean
  error: string
  quotaRefusal?: string
  blockedTurn?: boolean
  copied?: 'text' | 'withoutFiles'
}

// Kept in memory by the workbench, scoped to one owner/project/leaf. The lock
// is synchronous and survives switching away and back while IPC is pending.
export class DraftSession {
  state: Snapshot = { text: '', items: [], busy: '', error: '' }
  draftId?: string
  requestKey?: string
  optionsKey?: string

  private listeners = new Set<() => void>()
  readonly scope: Scope
  readonly parent: string | null

  readonly drafts?: Map<string, ChatDraft>

  constructor(scope: Scope, parent: string | null, drafts?: Map<string, ChatDraft>) {
    this.drafts = drafts
    this.scope = scope
    this.parent = parent
  }

  snapshot = (): Snapshot => this.state
  /** Files uploaded outside the draft join it with this ID. */
  uploadDraftId = (): string | undefined => this.draftId
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  update(patch: Partial<Snapshot>): void {
    this.state = { ...this.state, ...patch }
    for (const listener of this.listeners) {
      listener()
    }
  }

  async checkRecovery(
    api: ChatApi,
    recovery: Recovery,
    current: () => boolean,
    phase: 'upload' | 'send'
  ): Promise<boolean> {
    const context = this.state.items.some((item) => item.context)
    const valid = await verifyRecoveryAccess(api, recovery, context, current, phase).catch(
      () => false
    )
    if (valid && current()) {
      return true
    }
    this.update({
      error: translate(
        'roan.restoreVerifyFailed',
        'Couldn’t verify the account, project or original task. Refresh and try again.'
      )
    })
    return false
  }

  async copyInputTo(
    target: DraftSession,
    api: Pick<RoanApi, 'getAuthStatus' | 'listProjects'>,
    projectValue: (project: RoanProjectOption) => string,
    current: () => boolean
  ): Promise<boolean> {
    const { text, items, busy, blockedTurn } = this.state
    const { project, expectedOwner } = this.scope
    if (
      !blockedTurn ||
      !this.parent ||
      busy ||
      !text.trim() ||
      target.parent !== null ||
      !project ||
      !expectedOwner ||
      target.scope.project !== project ||
      target.scope.expectedOwner !== expectedOwner ||
      !current()
    ) {
      return false
    }
    this.update({
      busy: translate(
        'roan.checkingAccountAndProjectAccess',
        'Checking account and project access…'
      )
    })
    try {
      const auth = await api.getAuthStatus()
      if (!current()) {
        return false
      }
      if (!auth.configured || !auth.me || !auth.reviewOwner) {
        throw new Error('Could not verify the current account')
      }
      if (auth.reviewOwner !== expectedOwner) {
        this.update({
          error: translate(
            'roan.accountChangedDraftKeptInTheOriginalAccount',
            'Account changed. Draft kept in the original account and not copied.'
          ),
          blockedTurn: false
        })
        return false
      }
      const list = await api.listProjects()
      if (!current()) {
        return false
      }
      if (list.errorCode === 'PROJECT_FORBIDDEN') {
        this.update({
          error: translate(
            'roan.noProjectAccessDraftKeptAndNotCopied',
            'No project access. Draft kept and not copied.'
          ),
          blockedTurn: false
        })
        return false
      }
      if (!list.ok || !Array.isArray(list.projects)) {
        throw new Error('Could not verify project access')
      }
      if (!list.projects.some((p) => projectValue(p) === project)) {
        this.update({
          error: translate(
            'roan.projectUnavailableDraftKeptAndNotCopiedRefresh',
            'Project unavailable. Draft kept and not copied. Refresh the list.'
          )
        })
        return false
      }
      // Never merge with an existing root, including a pending upload or an unconfirmed send.
      const root = target.snapshot()
      if (
        root.busy ||
        root.text ||
        root.history ||
        root.recovery ||
        root.items.length ||
        root.uncertain ||
        target.requestKey ||
        target.draftId
      ) {
        this.update({
          error: translate(
            'roan.theNewConversationIsBusyOrHasA',
            'The new conversation is busy or has a draft. Open + New conversation, handle the ROAN compute pool draft, then copy again.'
          )
        })
        return false
      }
      target.update({ text, error: '', copied: items.length ? 'withoutFiles' : 'text' })
      return true
    } catch {
      this.update({
        error: translate(
          'roan.cantVerifyAccessDraftKeptAndNotCopied',
          'Can’t verify access. Draft kept and not copied. Refresh and retry.'
        )
      })
      return false
    } finally {
      this.update({ busy: '' })
    }
  }

  allowNativeRetry(): void {
    if (!this.state.busy) {
      this.update({ uncertain: false, error: '' })
    }
  }

  async openNative(run: (prompt: string) => Promise<Outcome>): Promise<boolean> {
    if (this.state.busy || this.state.uncertain || this.state.items.length) {
      return false
    }
    this.update({ busy: translate('roan.opening', 'Opening…'), error: '' })
    try {
      const outcome = await run(this.state.text)
      if (outcome === 'sent' || outcome === 'draft') {
        this.update({ text: '' })
        return true
      }
      this.update(
        outcome === 'unknown'
          ? {
              uncertain: true,
              error: translate(
                'roan.deliveryNotConfirmedCheckNativeChatBeforeResending',
                'Delivery not confirmed. Check native chat before resending.'
              )
            }
          : {
              error: translate(
                'roan.notSentCheckTheAccountHostAndFolder',
                'Not sent. Check the account, host and folder, then refresh and retry.'
              )
            }
      )
    } catch {
      this.update({
        error: translate(
          'roan.cantOpenNativeChatDraftSaved',
          'Can’t open native chat. Draft saved.'
        )
      })
    } finally {
      this.update({ busy: '' })
    }
    return false
  }
}
