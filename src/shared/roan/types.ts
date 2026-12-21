/** ROAN IDE × ROAN 调度中心（https://agents.roan.life）共享类型。 */

export type RoanStatus =
  | 'queued'
  | 'leased'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'cancelled'
  | string

export type RoanMe = {
  name?: string
  role?: string
  via?: string
  role_label?: string
  email?: string
  [key: string]: unknown
}

export type RoanProjectOption = {
  project?: string
  key?: string
  name?: string
  display_name?: string
  [key: string]: unknown
}

/** 项目执行器（ProjectPrefs.default_adapter）：'' 自动，claude_code 只用 Claude，codex 只用 GPT。 */
export type RoanProjectAdapter = '' | 'claude_code' | 'codex'

export type RoanCreateProjectOptions = {
  defaultAdapter?: RoanProjectAdapter
}

export type RoanTask = {
  id: string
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
  result?: unknown
  repo?: string | null
  branch?: string | null
  [key: string]: unknown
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

export type RoanTaskDetail = {
  receipts?: RoanReceiptEvent[]
  attachments?: unknown[]
} & RoanTask

export type RoanWorker = {
  id: string
  host?: string
  name?: string
  status?: string
  worker_label?: string
  adapters?: string[]
  slots?: { adapter: string; slots: number; running: number }[]
  slot_total?: number
  slot_running?: number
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

export type RoanAuthStatus = {
  configured: boolean
  source: 'keychain' | 'env' | 'none'
  keyPrefix: string | null
  baseUrl: string
  me: RoanMe | null
  reviewOwner?: string
  errorCode?: string
  errorMsg?: string
}

export type RoanSettings = {
  roanPoolClaudeEnabled?: boolean
  roanPoolCodexEnabled?: boolean
  baseUrl: string
  /** 兼容旧设置，ROAN 任务始终在调度中心执行。 */
  localExecutionEnabled: boolean
  pluginMarketplaceEnabled: boolean
  autoUpdateEnabled: boolean
  /** 上次选用的项目键（name），用于新建任务默认选中。 */
  lastProject?: string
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
  idempotencyKey?: string
  cwd?: string
  /** 已通过 uploadChatAttachment 上传的附件 ID（同一草稿）；不传或空数组时与纯文本提交一致。 */
  attachments?: string[]
}

/** 对话附件上传：字节由渲染层读取后交给主进程，主进程申请、直传、确认，返回附件 ID 与草稿 ID。 */
export type RoanChatAttachmentUploadInput = {
  expectedOwner: string
  project: string
  name: string
  mime: string
  bytes: Uint8Array
  /** 同一草稿追加文件时传上一次返回的 draftId。 */
  draftId?: string
}

export type RoanChatAttachmentUploadResult = {
  ok: boolean
  id?: string
  draftId?: string
  errorCode?: string
  errorMsg?: string
}

export type RoanChatAttachmentRemoveInput = {
  expectedOwner: string
  project: string
  id: string
}

/** 保存任务输出文件：主进程弹出保存对话框，渲染层不传本地路径或链接。 */
export type RoanChatOutputSaveInput = {
  expectedOwner: string
  project: string
  taskId: string
  id: string
}

export type RoanChatResult = {
  ok: boolean
  errorCode?: string
  errorMsg?: string
}

export type RoanSubmitResult = {
  ok: boolean
  task?: RoanTask
  created?: boolean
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
  id?: string
  kind?: string
  ts?: string
  payload?: unknown
  [key: string]: unknown
}

export type RoanTaskEventsResponse = {
  ok: boolean
  events?: RoanTaskEvent[]
  error?: string
}

export type RoanActionResult = {
  ok: boolean
  errorCode?: string
  errorMsg?: string
  [key: string]: unknown
}

export type RoanWebAuthResult = {
  ok: boolean
  errorCode?: string
  errorMsg?: string
  auth?: RoanAuthStatus
}

export type RoanWebAuthStarted = {
  /** 本次授权使用的调度中心地址。 */
  baseUrl: string
  mode: 'app' | 'loopback'
  /** 在系统浏览器打开的 /admin/connect/ide 授权地址。 */
  url: string
  expiresIn: number
}

export type RoanWebAuthStartResult = {
  /** 在系统浏览器打开的 /connect/ide 授权地址。 */
  url?: string
  /** 本机回环回调地址（127.0.0.1:<随机端口>/callback）。 */
  loopbackUrl?: string
  mode?: 'app' | 'loopback'
  expiresIn?: number
} & RoanActionResult

export type RoanApi = {
  getAuthStatus(): Promise<RoanAuthStatus>
  logout(): Promise<RoanActionResult>
  /** 网页授权：打开调度中心 /connect/ide，监听 roan://auth 与本机回环回调。 */
  startWebAuth(baseUrl?: string, options?: { loopback?: boolean }): Promise<RoanWebAuthStartResult>
  cancelWebAuth(): Promise<RoanActionResult>
  consumeWebAuthResult(): Promise<RoanWebAuthResult | null>
  onWebAuthResult(listener: (result: RoanWebAuthResult) => void): () => void
  /** 网页授权已开始（界面按钮或 roan://login 深链触发）。 */
  onWebAuthStarted(listener: (started: RoanWebAuthStarted) => void): () => void
  measurePoolLatency(
    provider: 'claude' | 'codex'
  ): Promise<{ ok: boolean; firstTextMs?: number; errorMsg?: string }>
  getSettings(): Promise<RoanSettings>
  updateSettings(patch: Partial<RoanSettings>): Promise<RoanSettings>
  repoInfo(cwd: string): Promise<RoanRepoInfo>
  submitTask(input: RoanSubmitInput): Promise<RoanSubmitResult>
  /** 上传一个对话附件到（新建或已有）草稿；旧版主进程没有此方法。 */
  uploadChatAttachment?(
    input: RoanChatAttachmentUploadInput
  ): Promise<RoanChatAttachmentUploadResult>
  /** 从未提交的草稿中移除附件。 */
  removeChatAttachment?(input: RoanChatAttachmentRemoveInput): Promise<RoanChatResult>
  /** 把任务的已授权输出文件保存到用户在保存对话框中选择的位置。 */
  saveChatOutput?(input: RoanChatOutputSaveInput): Promise<RoanChatResult>
  listProjects(): Promise<RoanActionResult & { projects?: RoanProjectOption[] }>
  createProject(
    name: string,
    options?: RoanCreateProjectOptions
  ): Promise<RoanActionResult & { project?: RoanProjectOption }>
  /** POST /v1/projects/{name}/repos：给项目关联一个仓库。 */
  addProjectRepo(project: string, repo: string): Promise<RoanActionResult>
  listTasks(options?: {
    limit?: number
    status?: string
    project?: string
  }): Promise<RoanActionResult & { tasks?: RoanTask[] }>
  getTask(taskId: string): Promise<RoanActionResult & { task?: RoanTaskDetail }>
  getTaskEvents(taskId: string): Promise<RoanTaskEventsResponse>
  listEvents(options?: {
    since?: string
    limit?: number
  }): Promise<RoanActionResult & { events?: RoanReceiptEvent[]; next?: string }>
  listWorkers(): Promise<
    RoanActionResult & { workers?: RoanWorker[]; server?: RoanWorkersResponse['server'] }
  >
  cancelTask(taskId: string): Promise<RoanActionResult & { task?: RoanTask }>
  fetchRef(input: { cwd: string; ref: string; remote?: string }): Promise<RoanFetchResult>
  getDiff(input: RoanDiffInput): Promise<RoanDiffResponse>
  mergeRef(input: RoanMergeInput): Promise<RoanMergeResult>
  setComments(scope: RoanReviewScope, comments: RoanLineComment[]): Promise<RoanActionResult>
  getComments(scope: RoanReviewScope): Promise<RoanLineComment[]>
  openExternal(url: string): Promise<void>
  onAuthChanged(listener: (status: RoanAuthStatus) => void): () => void
}
