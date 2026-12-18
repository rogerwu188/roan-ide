import { ipcRenderer } from 'electron'
import type {
  RoanActionResult,
  RoanApi,
  RoanAuthStatus,
  RoanDiffResponse,
  RoanEventsResponse,
  RoanFetchResult,
  RoanLineComment,
  RoanLoginResult,
  RoanMergeResult,
  RoanProjectOption,
  RoanRepoInfo,
  RoanSettings,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanWebAuthResult,
  RoanWebAuthStartResult,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEventsResponse,
  RoanWorker,
  RoanWorkersResponse
} from '../../../shared/roan/types'

export const roanApi: RoanApi = {
  getAuthStatus: (): Promise<RoanAuthStatus> => ipcRenderer.invoke('roan:getAuthStatus'),
  loginWithKey: (key: string, baseUrl?: string): Promise<RoanLoginResult> =>
    ipcRenderer.invoke('roan:loginWithKey', key, baseUrl),
  logout: (): Promise<RoanActionResult> => ipcRenderer.invoke('roan:logout'),
  startWebAuth: (baseUrl?: string, options?: { loopback?: boolean }): Promise<RoanWebAuthStartResult> =>
    ipcRenderer.invoke('roan:startWebAuth', baseUrl, options),
  cancelWebAuth: (): Promise<RoanActionResult> => ipcRenderer.invoke('roan:cancelWebAuth'),
  exchangeCode: (code: string, baseUrl?: string): Promise<RoanLoginResult> =>
    ipcRenderer.invoke('roan:exchangeCode', code, baseUrl),
  consumeWebAuthResult: (): Promise<RoanWebAuthResult | null> =>
    ipcRenderer.invoke('roan:consumeWebAuthResult'),
  onWebAuthResult: (listener: (result: RoanWebAuthResult) => void): (() => void) => {
    const wrapped = (_event: unknown, result: RoanWebAuthResult): void => listener(result)
    ipcRenderer.on('roan:webAuthResult', wrapped)
    return () => ipcRenderer.removeListener('roan:webAuthResult', wrapped)
  },
  getSettings: (): Promise<RoanSettings> => ipcRenderer.invoke('roan:getSettings'),
  updateSettings: (patch: Partial<RoanSettings>): Promise<RoanSettings> =>
    ipcRenderer.invoke('roan:updateSettings', patch),
  repoInfo: (cwd: string): Promise<RoanRepoInfo> => ipcRenderer.invoke('roan:repoInfo', cwd),
  submitTask: (input: RoanSubmitInput): Promise<RoanSubmitResult> =>
    ipcRenderer.invoke('roan:submitTask', input),
  listProjects: (): Promise<RoanActionResult & { projects?: RoanProjectOption[] }> =>
    ipcRenderer.invoke('roan:listProjects'),
  createProject: (name: string): Promise<RoanActionResult & { project?: RoanProjectOption }> =>
    ipcRenderer.invoke('roan:createProject', name),
  listTasks: (
    options?: { limit?: number; status?: string; project?: string }
  ): Promise<RoanActionResult & { tasks?: RoanTask[] }> => ipcRenderer.invoke('roan:listTasks', options),
  getTask: (taskId: string): Promise<RoanActionResult & { task?: RoanTaskDetail }> =>
    ipcRenderer.invoke('roan:getTask', taskId),
  getTaskEvents: (taskId: string): Promise<RoanTaskEventsResponse> =>
    ipcRenderer.invoke('roan:getTaskEvents', taskId),
  listEvents: (
    options?: { since?: string; limit?: number }
  ): Promise<RoanActionResult & Pick<RoanEventsResponse, 'events' | 'next'>> =>
    ipcRenderer.invoke('roan:listEvents', options),
  listWorkers: (): Promise<RoanActionResult & { workers?: RoanWorker[]; server?: RoanWorkersResponse['server'] }> =>
    ipcRenderer.invoke('roan:listWorkers'),
  cancelTask: (taskId: string): Promise<RoanActionResult & { task?: RoanTask }> =>
    ipcRenderer.invoke('roan:cancelTask', taskId),
  fetchRef: (input: { cwd: string; ref: string; remote?: string }): Promise<RoanFetchResult> =>
    ipcRenderer.invoke('roan:fetchRef', input),
  getDiff: (input: {
    cwd: string
    ref: string
    baseRef?: string
    fetch?: boolean
    remote?: string
  }): Promise<RoanDiffResponse> => ipcRenderer.invoke('roan:getDiff', input),
  mergeRef: (input: { cwd: string; ref: string }): Promise<RoanMergeResult> =>
    ipcRenderer.invoke('roan:mergeRef', input),
  setComments: (comments: RoanLineComment[]): Promise<RoanActionResult> =>
    ipcRenderer.invoke('roan:setComments', comments),
  getComments: (): Promise<RoanLineComment[]> => ipcRenderer.invoke('roan:getComments'),
  openExternal: (url: string): Promise<void> => ipcRenderer.invoke('roan:openExternal', url),
  onAuthChanged: (listener: (status: RoanAuthStatus) => void): (() => void) => {
    const wrapped = (_event: unknown, status: RoanAuthStatus): void => listener(status)
    ipcRenderer.on('roan:authChanged', wrapped)
    return () => ipcRenderer.removeListener('roan:authChanged', wrapped)
  }
}
