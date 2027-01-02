import type { RoanWorkspaceInput, RoanTransferApi } from './transfer-types'
export type * from './transfer-types'
import type { PoolOverview } from './pool-summary'
import type { ControllerApi } from './controller'
/** ROAN IDE × ROAN 调度中心（http://127.0.0.1:8787）共享类型。 */
import type { RoanProjectApi, RoanProjectOption } from './project-types'
export type * from './project-types'
import type { RoanActionResult, RoanAuthApi } from './auth-types'
export type * from './auth-types'
import type { RoanTaskStatusFields } from './task-status-types'
export type * from './task-status-types'
import type { RoanModelsResponse } from './task-model'

export type RoanStatus =
  | 'queued'
  | 'leased'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | string

export type RoanTask = RoanTaskStatusFields & {
  id: string
  submitter?: string | null
  client_app?: string | null
  source?: string | null
  title?: string | null
  prompt?: string | null
  status: RoanStatus
  project?: string | null
  display_name?: string | null
  worker_id?: string | null
  worker_label?: string | null
  adapter?: string | null
  error_code?: string | null
  error_msg?: string | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  continued_from?: string | null
  allow_dispatch_tools?: boolean
  result?: unknown
  final_text?: string | null
  repo?: string | null
  branch?: string | null
  [key: string]: unknown
}

export type RoanTaskListOptions = {
  limit?: number
  status?: string
  project?: string
  submitter?: string
}

export type RoanTaskListResponse = {
  tasks: RoanTask[]
  [key: string]: unknown
}

export type RoanReceiptEvent = {
  seq: number
  ts: string
  task_id: string
  title?: string
  type: string
  project?: string
  display_name?: string
  status?: string
  branch?: string | null
  [key: string]: unknown
}

export type RoanEventsResponse = {
  events: RoanReceiptEvent[]
  next?: string
  unacked?: number
  acked?: string
}

export type RoanTaskAddition = {
  id: string | number
  prompt: string
  state: 'pending' | 'received' | 'done' | 'failed'
  reply?: string | null
  reason?: string | null
  attachments?: unknown[]
  created_at?: string
}

export type RoanTaskDetail = {
  /** Only authenticated task details can attest to ownership and pre-execution failure. */
  recovery_scope?: {
    own: true
    input_count: number | null
    prep_failed: boolean
  }
  receipts?: RoanReceiptEvent[]
  attachments?: unknown[]
  additions?: RoanTaskAddition[]
} & RoanTask

export type RoanWorker = {
  id: string
  host?: string
  name?: string
  status?: string
  worker_label?: string
  adapters?: string[]
  slots?: { adapter: string; slots: number; running: number }[]
  machine?: { pool_state?: string }
  slot_total?: number
  slot_running?: number
  slot_available?: number
  running?: number
  running_tasks?: { id: string; title?: string }[]
  heartbeat_age_s?: number | null
  no_usable_executor?: boolean
  [key: string]: unknown
}

export type RoanWorkersResponse = {
  workers: RoanWorker[]
  server?: { disk_free_mb?: number | null }
  [key: string]: unknown
}

export type RoanSubmitInput = {
  /** 仅在本机校验，防止账号切换后使用上一位用户的草稿。 */
  expectedOwner?: string
  prompt: string
  title?: string
  project?: string
  repo?: string
  push?: boolean
  baseRef?: string
  continueFrom?: string
  allowDispatchTools?: boolean
  appendIfActive?: boolean
  idempotencyKey?: string
  cwd?: string
  /** 已通过 uploadChatAttachment 上传的附件 ID（同一草稿）；不传或空数组时与纯文本提交一致。 */
  attachments?: string[]
  /** 随任务发送的本地代码快照（prepareWorkspace 的返回）。 */
  workspace?: RoanWorkspaceInput
  /** 指定执行器；续写时沿用上一个任务的执行器。 */
  adapter?: 'claude_code' | 'codex'
  /** 可选：指定模型（POST /v1/tasks model）；不传时按机器默认。 */
  model?: string
  /** 可选：推理强度（reasoning_effort，只对 Codex 生效）。 */
  reasoningEffort?: string
}

export type RoanSubmitResult = {
  ok: boolean
  task?: RoanTaskDetail
  created?: boolean
  appended?: boolean
  addition?: RoanTaskAddition
  errorCode?: string
  errorMsg?: string
  projects?: RoanProjectOption[]
  status?: number
}

export type RoanRepoInfo = {
  ok: boolean
  cwd?: string
  repo?: string
  branch?: string
  remoteUrl?: string
  remoteName?: string
  detached?: boolean
  error?: string
}

export type RoanDiffLine = {
  type: 'context' | 'add' | 'del'
  oldLine: number | null
  newLine: number | null
  text: string
}

export type RoanDiffHunk = {
  header: string
  oldStart: number
  oldLines: number
  newStart: number
  newLines: number
  lines: RoanDiffLine[]
}

export type RoanDiffFile = {
  path: string
  oldPath?: string
  status: 'modified' | 'added' | 'deleted' | 'renamed' | string
  additions: number
  deletions: number
  binary?: boolean
  hunks: RoanDiffHunk[]
}

export type RoanFetchResult = {
  ok: boolean
  ref?: string
  remote?: string
  error?: string
  output?: string
}

export type RoanDiffInput = {
  cwd: string
  ref: string
  repo?: string
  baseRef?: string
  fetch?: boolean
  remote?: string
}

export type RoanMergeInput = Pick<RoanDiffInput, 'cwd' | 'ref' | 'repo'> & {
  currentBranch: string
  headSha: string
  targetSha: string
}

export type RoanDiffResponse = {
  ok: boolean
  headSha?: string
  targetSha?: string
  ref?: string
  baseRef?: string
  currentBranch?: string
  mergeBase?: string
  files?: RoanDiffFile[]
  fetched?: boolean
  fetchError?: string
  errorCode?: string
  error?: string
}

export type RoanMergeResult = {
  ok: boolean
  merged?: boolean
  conflict?: boolean
  branch?: string
  output?: string
  error?: string
}

export type RoanReviewScope = {
  owner: string
  taskId: string
  ref: string
  project?: string
  repo?: string
}

export type RoanLineComment = {
  id: string
  file: string
  line: number
  side: 'new' | 'old'
  text: string
  createdAt: string
}

export type RoanTaskEvent = {
  id?: string | number
  kind?: string
  ts?: string
  payload?: unknown
  [key: string]: unknown
}

export type RoanTaskEventsResponse = {
  ok: boolean
  events?: RoanTaskEvent[]
  forbidden?: boolean
  more?: boolean
  error?: string
}

export type RoanTaskStreamUpdate =
  | { type: 'snapshot'; events: RoanTaskEvent[] }
  | { type: 'event'; event: RoanTaskEvent }
  | { type: 'forbidden' | 'end' | 'unavailable' }

export type RoanApi = RoanAuthApi &
  ControllerApi &
  RoanProjectApi &
  RoanTransferApi & {
    repoInfo(cwd: string): Promise<RoanRepoInfo>
    submitTask(input: RoanSubmitInput): Promise<RoanSubmitResult>
    listTasks(options?: RoanTaskListOptions): Promise<RoanActionResult & { tasks?: RoanTask[] }>
    getTask(taskId: string): Promise<RoanActionResult & { task?: RoanTaskDetail }>
    getTaskEvents(taskId: string): Promise<RoanTaskEventsResponse>
    watchTaskEvents?(taskId: string, receive: (update: RoanTaskStreamUpdate) => void): () => void
    olderTaskEvents?(taskId: string, before: number): Promise<RoanTaskEventsResponse>
    listEvents(options?: {
      since?: string
      limit?: number
    }): Promise<RoanActionResult & { events?: RoanReceiptEvent[]; next?: string }>
    listWorkers(view?: 'pool'): Promise<
      RoanActionResult & {
        workers?: RoanWorker[]
        server?: RoanWorkersResponse['server']
        summary?: PoolOverview
      }
    >
    cancelTask(taskId: string): Promise<RoanActionResult & { task?: RoanTask }>
    listModels(): Promise<RoanActionResult & { models?: RoanModelsResponse }>
    fetchRef(input: { cwd: string; ref: string; remote?: string }): Promise<RoanFetchResult>
    getDiff(input: RoanDiffInput): Promise<RoanDiffResponse>
    mergeRef(input: RoanMergeInput): Promise<RoanMergeResult>
    setComments(scope: RoanReviewScope, comments: RoanLineComment[]): Promise<RoanActionResult>
    getComments(scope: RoanReviewScope): Promise<RoanLineComment[]>
    openExternal(url: string): Promise<void>
  }
