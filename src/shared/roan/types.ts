/** ROAN IDE × ROAN 调度中心（https://agents.roan.life）共享类型。 */

export type RoanStatus = 'queued' | 'leased' | 'running' | 'succeeded' | 'failed' | 'cancelled' | string

export interface RoanMe {
  name?: string
  role?: string
  via?: string
  role_label?: string
  email?: string
  [key: string]: unknown
}

export interface RoanProjectOption {
  project?: string
  key?: string
  name?: string
  display_name?: string
  [key: string]: unknown
}

export interface RoanTask {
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
  branch?: string | null
  [key: string]: unknown
}

export interface RoanTaskListResponse {
  tasks: RoanTask[]
  [key: string]: unknown
}

export interface RoanReceiptEvent {
  seq: number
  ts: string
  task_id: string
  title?: string
  type: string
  project?: string
  display_name?: string
  status?: string
  [key: string]: unknown
}

export interface RoanEventsResponse {
  events: RoanReceiptEvent[]
  next?: string
  unacked?: number
  acked?: string
}

export interface RoanTaskDetail extends RoanTask {
  receipts?: RoanReceiptEvent[]
  attachments?: unknown[]
}

export interface RoanWorker {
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

export interface RoanWorkersResponse {
  workers: RoanWorker[]
  server?: { disk_free_mb?: number | null }
  [key: string]: unknown
}

export interface RoanAuthStatus {
  configured: boolean
  source: 'keychain' | 'env' | 'none'
  keyPrefix: string | null
  baseUrl: string
  me: RoanMe | null
  errorCode?: string
  errorMsg?: string
}

export interface RoanSettings {
  baseUrl: string
  /** 设置「高级：本机执行」，默认关。 */
  localExecutionEnabled: boolean
  pluginMarketplaceEnabled: boolean
  autoUpdateEnabled: boolean
  /** 上次选用的项目键（name），用于新建任务默认选中。 */
  lastProject?: string
}

export interface RoanSubmitInput {
  prompt: string
  title?: string
  project?: string
  repo?: string
  baseRef?: string
  continueFrom?: string
  idempotencyKey?: string
  cwd?: string
}

export interface RoanSubmitResult {
  ok: boolean
  task?: RoanTask
  created?: boolean
  errorCode?: string
  errorMsg?: string
  projects?: RoanProjectOption[]
  status?: number
}

export interface RoanRepoInfo {
  ok: boolean
  cwd?: string
  repo?: string
  branch?: string
  remoteUrl?: string
  error?: string
}

export interface RoanDiffLine {
  type: 'context' | 'add' | 'del'
  oldLine: number | null
  newLine: number | null
  text: string
}

export interface RoanDiffHunk {
  header: string
  oldStart: number
  oldLines: number
  newStart: number
  newLines: number
  lines: RoanDiffLine[]
}

export interface RoanDiffFile {
  path: string
  oldPath?: string
  status: 'modified' | 'added' | 'deleted' | 'renamed' | string
  additions: number
  deletions: number
  binary?: boolean
  hunks: RoanDiffHunk[]
}

export interface RoanFetchResult {
  ok: boolean
  ref?: string
  remote?: string
  error?: string
  output?: string
}

export interface RoanDiffResponse {
  ok: boolean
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

export interface RoanMergeResult {
  ok: boolean
  merged?: boolean
  conflict?: boolean
  branch?: string
  output?: string
  error?: string
}

export interface RoanLineComment {
  id: string
  file: string
  line: number
  side: 'new' | 'old'
  text: string
  createdAt: string
}

export interface RoanTaskEvent {
  id?: string
  kind?: string
  ts?: string
  payload?: unknown
  [key: string]: unknown
}

export interface RoanTaskEventsResponse {
  ok: boolean
  events?: RoanTaskEvent[]
  error?: string
}

export interface RoanLoginResult {
  ok: boolean
  auth?: RoanAuthStatus
  errorCode?: string
  errorMsg?: string
}

export interface RoanActionResult {
  ok: boolean
  errorCode?: string
  errorMsg?: string
  [key: string]: unknown
}

export interface RoanWebAuthResult {
  ok: boolean
  errorCode?: string
  errorMsg?: string
  auth?: RoanAuthStatus
}

export interface RoanWebAuthStartResult extends RoanActionResult {
  /** 在系统浏览器打开的 /connect/ide 授权地址。 */
  url?: string
  /** 本机回环回调地址（127.0.0.1:<随机端口>/callback）。 */
  loopbackUrl?: string
  mode?: 'app' | 'loopback'
  expiresIn?: number
}

export interface RoanApi {
  getAuthStatus(): Promise<RoanAuthStatus>
  loginWithKey(key: string, baseUrl?: string): Promise<RoanLoginResult>
  logout(): Promise<RoanActionResult>
  /** 网页授权：打开调度中心 /connect/ide，监听 roan://auth 与本机回环回调。 */
  startWebAuth(baseUrl?: string, options?: { loopback?: boolean }): Promise<RoanWebAuthStartResult>
  cancelWebAuth(): Promise<RoanActionResult>
  /** 粘贴一次性授权码（eci_…）直接换取个人密钥。 */
  exchangeCode(code: string, baseUrl?: string): Promise<RoanLoginResult>
  consumeWebAuthResult(): Promise<RoanWebAuthResult | null>
  onWebAuthResult(listener: (result: RoanWebAuthResult) => void): () => void
  getSettings(): Promise<RoanSettings>
  updateSettings(patch: Partial<RoanSettings>): Promise<RoanSettings>
  repoInfo(cwd: string): Promise<RoanRepoInfo>
  submitTask(input: RoanSubmitInput): Promise<RoanSubmitResult>
  listProjects(): Promise<RoanActionResult & { projects?: RoanProjectOption[] }>
  createProject(name: string): Promise<RoanActionResult & { project?: RoanProjectOption }>
  listTasks(options?: { limit?: number; status?: string; project?: string }): Promise<RoanActionResult & { tasks?: RoanTask[] }>
  getTask(taskId: string): Promise<RoanActionResult & { task?: RoanTaskDetail }>
  getTaskEvents(taskId: string): Promise<RoanTaskEventsResponse>
  listEvents(options?: { since?: string; limit?: number }): Promise<RoanActionResult & { events?: RoanReceiptEvent[]; next?: string }>
  listWorkers(): Promise<RoanActionResult & { workers?: RoanWorker[]; server?: RoanWorkersResponse['server'] }>
  cancelTask(taskId: string): Promise<RoanActionResult & { task?: RoanTask }>
  fetchRef(input: { cwd: string; ref: string; remote?: string }): Promise<RoanFetchResult>
  getDiff(input: { cwd: string; ref: string; baseRef?: string; fetch?: boolean; remote?: string }): Promise<RoanDiffResponse>
  mergeRef(input: { cwd: string; ref: string }): Promise<RoanMergeResult>
  setComments(comments: RoanLineComment[]): Promise<RoanActionResult>
  getComments(): Promise<RoanLineComment[]>
  openExternal(url: string): Promise<void>
  onAuthChanged(listener: (status: RoanAuthStatus) => void): () => void
}
