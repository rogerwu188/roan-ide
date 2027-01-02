import { ipcRenderer } from 'electron'
import type {
  RoanActionResult,
  RoanApi,
  RoanAuthStatus,
  RoanChatAttachmentRemoveInput,
  RoanChatAttachmentUploadInput,
  RoanChatAttachmentUploadResult,
  RoanChatOutputSaveInput,
  RoanChatResult,
  RoanCreateProjectOptions,
  RoanEventsResponse,
  RoanFetchResult,
  RoanProjectOption,
  RoanRepoInfo,
  RoanSettings,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanWebAuthResult,
  RoanWebAuthStarted,
  RoanWebAuthStartResult,
  RoanTask,
  RoanTaskDetail,
  RoanTaskEventsResponse,
  RoanTaskStreamUpdate
} from '../../../shared/roan/types'

let subscription = 0
export const roanApi: RoanApi = {
  controller: (scope, command) => ipcRenderer.invoke('roan:controller', scope, command),
  onControllerChanged(listener) {
    const receive = (_event: unknown, scope: Parameters<typeof listener>[0]) => listener(scope)
    ipcRenderer.on('roan:controllerChanged', receive)
    return () => ipcRenderer.removeListener('roan:controllerChanged', receive)
  },
  automation: (request) => ipcRenderer.invoke('roan:automation', request),
  getMemberQuota: (owner, afterTurn) => ipcRenderer.invoke('roan:getMemberQuota', owner, afterTurn),
  getPoolChatSupport: () => ipcRenderer.invoke('roan:getPoolChatSupport'),
  chatSite: (id, providerId) => ipcRenderer.invoke('roan:chatSite', id, providerId),
  onChatSite(listener) {
    const receive = (_event: unknown, ...args: Parameters<typeof listener>) => listener(...args)
    ipcRenderer.on('roan:chatSiteChanged', receive)
    return () => {
      ipcRenderer.removeListener('roan:chatSiteChanged', receive)
    }
  },
  consumeLoginSite: () => ipcRenderer.invoke('roan:consumeLoginSite'),
  onLoginSuggested(listener) {
    const receive = (): void => listener()
    ipcRenderer.on('roan:loginSuggested', receive)
    return () => ipcRenderer.removeListener('roan:loginSuggested', receive)
  },
  switchAccount: (owner) => ipcRenderer.invoke('roan:switchAccount', owner),
  findSites: (email) => ipcRenderer.invoke('roan:findSites', email),
  watchLiveWait(sessionId, listener) {
    const channel = `roan:liveWaitChanged:${sessionId}`
    let revision = 0
    const refresh = () => {
      const current = ++revision
      void ipcRenderer.invoke('roan:getLiveWait', sessionId).then(
        (wait) => {
          if (revision === current) {
            listener(wait)
          }
        },
        () => {
          if (revision === current) {
            listener(null)
          }
        }
      )
    }
    ipcRenderer.on(channel, refresh)
    refresh()
    return () => {
      revision++
      ipcRenderer.removeListener(channel, refresh)
    }
  },
  stopLiveWait: (sessionId, id) => ipcRenderer.invoke('roan:stopLiveWait', sessionId, id),
  getAuthStatus: (): Promise<RoanAuthStatus> => ipcRenderer.invoke('roan:getAuthStatus'),
  logout: (): Promise<RoanActionResult> => ipcRenderer.invoke('roan:logout'),
  startWebAuth: (
    baseUrl?: string,
    options?: { loopback?: boolean; email?: string }
  ): Promise<RoanWebAuthStartResult> => ipcRenderer.invoke('roan:startWebAuth', baseUrl, options),
  cancelWebAuth: (): Promise<RoanActionResult> => ipcRenderer.invoke('roan:cancelWebAuth'),
  consumeWebAuthResult: (): Promise<RoanWebAuthResult | null> =>
    ipcRenderer.invoke('roan:consumeWebAuthResult'),
  onWebAuthResult: (listener: (result: RoanWebAuthResult) => void): (() => void) => {
    const wrapped = (_event: unknown, result: RoanWebAuthResult): void => listener(result)
    ipcRenderer.on('roan:webAuthResult', wrapped)
    return () => ipcRenderer.removeListener('roan:webAuthResult', wrapped)
  },
  onWebAuthStarted: (listener: (started: RoanWebAuthStarted) => void): (() => void) => {
    const wrapped = (_event: unknown, started: RoanWebAuthStarted): void => listener(started)
    ipcRenderer.on('roan:webAuthStarted', wrapped)
    return () => ipcRenderer.removeListener('roan:webAuthStarted', wrapped)
  },
  getSettings: (): Promise<RoanSettings> => ipcRenderer.invoke('roan:getSettings'),
  updateSettings: (patch: Partial<RoanSettings>): Promise<RoanSettings> =>
    ipcRenderer.invoke('roan:updateSettings', patch),
  repoInfo: (cwd: string): Promise<RoanRepoInfo> => ipcRenderer.invoke('roan:repoInfo', cwd),
  submitTask: (input: RoanSubmitInput): Promise<RoanSubmitResult> =>
    ipcRenderer.invoke('roan:submitTask', input),
  onTransferProgress(listener) {
    const receive = (_event: unknown, update: Parameters<typeof listener>[0]) => listener(update)
    ipcRenderer.on('roan:transferProgress', receive)
    return () => ipcRenderer.removeListener('roan:transferProgress', receive)
  },
  checkWorkspace: (input) => ipcRenderer.invoke('roan:checkWorkspace', input),
  prepareWorkspace: (input) => ipcRenderer.invoke('roan:prepareWorkspace', input),
  applyWorkspace: (input) => ipcRenderer.invoke('roan:applyWorkspace', input),
  uploadChatAttachment: (
    input: RoanChatAttachmentUploadInput
  ): Promise<RoanChatAttachmentUploadResult> =>
    ipcRenderer.invoke('roan:uploadChatAttachment', input),
  copyChatInput: (input) => ipcRenderer.invoke('roan:copyChatInput', input),
  removeChatAttachment: (input: RoanChatAttachmentRemoveInput): Promise<RoanChatResult> =>
    ipcRenderer.invoke('roan:removeChatAttachment', input),
  pendingChatDownloads: (scope) => ipcRenderer.invoke('roan:pendingChatDownloads', scope),
  cancelChatDownload: (input) => ipcRenderer.invoke('roan:cancelChatDownload', input),
  saveChatOutput: (input: RoanChatOutputSaveInput) =>
    ipcRenderer.invoke('roan:saveChatOutput', input, 'downloads'),
  previewChatOutput: (input) => ipcRenderer.invoke('roan:previewChatOutput', input),
  revealChatOutput: (token) => ipcRenderer.invoke('roan:revealChatOutput', token),
  listProjects: () => ipcRenderer.invoke('roan:listProjects'),
  createProject: (
    name: string,
    options?: RoanCreateProjectOptions
  ): Promise<RoanActionResult & { project?: RoanProjectOption }> =>
    ipcRenderer.invoke('roan:createProject', name, options),
  addProjectRepo: (project: string, repo: string): Promise<RoanActionResult> =>
    ipcRenderer.invoke('roan:addProjectRepo', project, repo),
  listTasks: (options): Promise<RoanActionResult & { tasks?: RoanTask[] }> =>
    ipcRenderer.invoke('roan:listTasks', options),
  getTask: (taskId: string): Promise<RoanActionResult & { task?: RoanTaskDetail }> =>
    ipcRenderer.invoke('roan:getTask', taskId),
  getTaskEvents: (taskId: string): Promise<RoanTaskEventsResponse> =>
    ipcRenderer.invoke('roan:getTaskEvents', taskId),
  watchTaskEvents(taskId, receive) {
    const token = ++subscription
    const listener = (_: unknown, id: number, update: RoanTaskStreamUpdate) => {
      if (id === token) {
        receive(update)
      }
    }
    ipcRenderer.on('roan:taskEvent', listener)
    void ipcRenderer
      .invoke('roan:watchTaskEvents', taskId, token)
      .catch(() => receive({ type: 'unavailable' }))
    return () => {
      ipcRenderer.removeListener('roan:taskEvent', listener)
      void ipcRenderer.invoke('roan:unwatchTaskEvents', token).catch(() => {})
    }
  },
  olderTaskEvents: (id, before) => ipcRenderer.invoke('roan:olderTaskEvents', id, before),
  listEvents: (options?: {
    since?: string
    limit?: number
  }): Promise<RoanActionResult & Pick<RoanEventsResponse, 'events' | 'next'>> =>
    ipcRenderer.invoke('roan:listEvents', options),
  listWorkers: (view) => ipcRenderer.invoke('roan:listWorkers', view),
  cancelTask: (taskId: string): Promise<RoanActionResult & { task?: RoanTask }> =>
    ipcRenderer.invoke('roan:cancelTask', taskId),
  listModels: () => ipcRenderer.invoke('roan:listModels'),
  fetchRef: (input: { cwd: string; ref: string; remote?: string }): Promise<RoanFetchResult> =>
    ipcRenderer.invoke('roan:fetchRef', input),
  getDiff: (input) => ipcRenderer.invoke('roan:getDiff', input),
  mergeRef: (input) => ipcRenderer.invoke('roan:mergeRef', input),
  setComments: (scope, comments) => ipcRenderer.invoke('roan:setComments', scope, comments),
  getComments: (scope) => ipcRenderer.invoke('roan:getComments', scope),
  openExternal: (url: string): Promise<void> => ipcRenderer.invoke('roan:openExternal', url),
  onAuthChanged: (listener: (status: RoanAuthStatus) => void): (() => void) => {
    const wrapped = (_event: unknown, status: RoanAuthStatus): void => listener(status)
    ipcRenderer.on('roan:authChanged', wrapped)
    return () => ipcRenderer.removeListener('roan:authChanged', wrapped)
  }
}
