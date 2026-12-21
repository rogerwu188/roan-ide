import type { Outcome } from './execution-target'
import type { RoanApi, RoanTask, RoanTaskDetail } from '../../../../shared/roan/types'
import { MAX_CHAT_ATTACHMENT_BYTES, MAX_DRAFT_FILES } from '../../../../shared/roan/chat-limits'

export type Scope = { expectedOwner: string; project: string }
export type ChatApi = Pick<RoanApi,
  'submitTask' | 'uploadChatAttachment' | 'removeChatAttachment' | 'saveChatOutput'
>

export function matchesScope(scope: Scope, owner: string | undefined, project: string, selected: string | null, parent: string | null): boolean {
  return Boolean(owner && project && owner === scope.expectedOwner && project === scope.project && selected === parent)
}

export function chatHeads(tasks: RoanTask[], project: string): RoanTask[] {
  const runs = tasks.filter(t => t.project === project && t.kind === 'run')
  const parents = new Set(runs.map(t => t.continued_from))
  // One row per leaf, including both sides of a fork. Never infer links from order or session.
  const byId = new Map(runs.map(t => [t.id, t]))
  return runs.filter(t => !parents.has(t.id)).map(leaf => {
    let root = leaf
    const seen = new Set([leaf.id])
    while (root.continued_from && !seen.has(root.continued_from)) {
      const previous = byId.get(root.continued_from)
      if (!previous) break
      seen.add(previous.id)
      root = previous
    }
    return {
      ...leaf,
      conversationTitle: root.title || root.prompt,
      visibleTurns: root.continued_from ? undefined : seen.size
    }
  })
}

export async function loadParents(
  leaf: RoanTaskDetail,
  read: (id: string) => Promise<RoanTaskDetail | undefined>,
  current: () => boolean
): Promise<RoanTaskDetail[]> {
  const seen = new Set([leaf.id])
  const parents: RoanTaskDetail[] = []
  let id = leaf.continued_from
  while (id) {
    if (!current() || seen.has(id) || leaf.kind !== 'run' || !leaf.project) throw Error()
    seen.add(id)
    const task = await read(id)
    if (!current() || !task || task.id !== id || task.project !== leaf.project || task.kind !== 'run') {
      throw Error()
    }
    parents.push(task)
    id = task.continued_from
  }
  return parents.reverse()
}

export function sendOnEnter(event: Pick<KeyboardEvent, 'key' | 'shiftKey' | 'isComposing' | 'keyCode' | 'repeat'>): boolean {
  return event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229 && !event.repeat
}

type Item = { name: string; file?: File; id?: string }
function attachmentError(count: number, size: number): string {
  if (count > MAX_DRAFT_FILES) return `每份草稿最多添加 ${MAX_DRAFT_FILES} 件附件。`
  if (!Number.isSafeInteger(size) || size < 0 || size > MAX_CHAT_ATTACHMENT_BYTES) {
    return `文件大小无效，单个附件不能超过 ${MAX_CHAT_ATTACHMENT_BYTES / 1024 / 1024} MiB。`
  }
  return ''
}

type Snapshot = {
  text: string
  items: Item[]
  busy: string
  uncertain?: boolean
  error: string
}

// Kept in memory by the workbench, scoped to one owner/project/leaf. The lock
// is synchronous and survives switching away and back while IPC is pending.
export class ChatDraft {
  private state: Snapshot = { text: '', items: [], busy: '', error: '' }
  private draftId?: string
  private requestKey?: string
  private listeners = new Set<() => void>()
  readonly scope: Scope
  readonly parent: string | null

  constructor(scope: Scope, parent: string | null) {
    this.scope = scope
    this.parent = parent
  }

  snapshot = (): Snapshot => this.state
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  private update(patch: Partial<Snapshot>): void {
    this.state = { ...this.state, ...patch }
    for (const listener of this.listeners) listener()
  }

  edit(text: string): void {
    if (this.state.busy || text === this.state.text) return
    this.requestKey = undefined
    this.update({ text, error: this.state.uncertain ? this.state.error : '' })
  }

  allowNativeRetry(): void {
    if (!this.state.busy) this.update({ uncertain: false, error: '' })
  }

  async openNative(run: (prompt: string) => Promise<Outcome>): Promise<boolean> {
    if (this.state.busy || this.state.uncertain || this.state.items.length) return false
    this.update({ busy: '正在打开…', error: '' })
    try {
      const outcome = await run(this.state.text)
      if (outcome === 'sent' || outcome === 'draft') {
        this.update({ text: '' })
        return true
      }
      this.update(outcome === 'unknown'
        ? { uncertain: true, error: '发送结果未确认，请先到原生聊天核对，避免重复。' }
        : { error: '未发送。请核对账号、主机和目录后刷新重试。' })
    } catch {
      this.update({ error: '无法打开原生聊天，草稿已保留。' })
    } finally {
      this.update({ busy: '' })
    }
    return false
  }

  async upload(api: ChatApi, files: File[], current: () => boolean): Promise<void> {
    if (this.state.busy || !current()) return
    // Validate the whole selection before retrying pending files or touching the draft.
    const count = this.state.items.length + files.length
    const issue = attachmentError(count, 0) ||
      [...this.state.items.flatMap(item => item.file ? [item.file] : []), ...files]
        .map(file => attachmentError(count, file.size)).find(Boolean)
    if (issue) {
      this.update({ error: issue + '本批未上传，请重新选择。原草稿已保留。' })
      return
    }
    const items: Item[] = [...this.state.items, ...files.map(file => ({ file, name: file.name }))]
    this.update({ busy: '上传中…', items: [...items], error: '' })
    try {
      for (const [index, item] of items.entries()) {
        if (!item.file) continue
        if (!current() || !api.uploadChatAttachment) throw Error()
        const before = attachmentError(this.state.items.length, item.file.size)
        if (before) {
          this.update({ error: before + '请移除后重新选择。' })
          return
        }
        const buffer = await item.file.arrayBuffer()
        if (!current()) throw Error()
        const bytes = new Uint8Array(buffer)
        const after = attachmentError(this.state.items.length, bytes.byteLength)
        if (after || bytes.byteLength !== item.file.size) {
          this.update({ error: (after || '读取期间文件大小发生变化。') + '请移除后重新选择。' })
          return
        }
        const result = await api.uploadChatAttachment({
          ...this.scope, name: item.name, mime: item.file.type || 'application/octet-stream',
          bytes, draftId: this.draftId
        })
        if (!result.ok || !result.id || items.some(other => other.id === result.id) ||
            !(result.draftId || this.draftId) ||
            (this.draftId && result.draftId && result.draftId !== this.draftId)) throw Error()
        this.draftId = result.draftId || this.draftId
        this.requestKey = undefined
        items[index] = { name: item.name, id: result.id }
        this.update({ items: [...items] })
      }
    } catch {
      this.update({ error: '附件上传未完成，请重试或移除未上传的文件。' })
    } finally {
      this.update({ busy: '' })
    }
  }

  async remove(api: ChatApi, item: Item): Promise<void> {
    if (this.state.busy || !this.state.items.includes(item)) return
    this.update({ busy: '移除中…' })
    try {
      if (item.id) {
        const result = await api.removeChatAttachment?.({ ...this.scope, id: item.id })
        if (!result?.ok) throw Error()
        this.requestKey = undefined
      }
      const items = this.state.items.filter(other => other !== item)
      if (!items.some(other => other.id)) this.draftId = undefined
      this.update({ items, error: '' })
    } catch {
      this.update({ error: '移除失败，附件仍在草稿中，请重试。' })
    } finally {
      this.update({ busy: '' })
    }
  }

  async send(api: ChatApi, newKey: () => string): Promise<RoanTask | undefined> {
    const { text, items, busy } = this.state
    const { project, expectedOwner } = this.scope
    if (!project || !expectedOwner || busy || !text.trim() || items.some(item => !item.id)) return
    this.update({ busy: '发送中…', error: '' })
    try {
      this.requestKey ??= newKey()
      const result = await api.submitTask({
        project, expectedOwner, prompt: text, idempotencyKey: this.requestKey,
        ...(this.parent ? { continueFrom: this.parent } : {}),
        ...(items.length ? { attachments: items.flatMap(item => item.id ? [item.id] : []) } : {})
      })
      const task = result.task
      if (!result.ok || !task?.id || task.project !== project || task.kind !== 'run' ||
          (task.continued_from ?? null) !== this.parent) {
        this.update({ error: result.status === 403 || result.status === 404 || result.errorCode === 'ROAN_ACCOUNT_CHANGED'
          ? '账号或项目权限已变化，请检查登录与项目权限。草稿已保留。'
          : '未确认发送成功，请核对任务列表后重试。草稿已保留。' })
        return
      }
      this.requestKey = undefined
      this.draftId = undefined
      this.update({ text: '', items: [] })
      return { ...task, prompt: task.prompt ?? text }
    } catch {
      this.update({ error: '连接中断，草稿已保留。直接重试将复用本次请求编号。' })
    } finally {
      this.update({ busy: '' })
    }
  }
}
