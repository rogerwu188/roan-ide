import { ipcMain } from 'electron'
import { translateMain } from '../i18n/main-translate'
import type {
  RoanActionResult,
  RoanCreateProjectOptions,
  RoanProjectOption
} from '../../shared/roan/types'
import type { AutomationRequest } from '../../shared/roan/automations'
import { listProjects, createProject, addProjectRepo, supportsDispatchTools } from './roan-client'
import { requestAutomation } from './roan-automations'

function createProjectResult(
  res: Awaited<ReturnType<typeof createProject>>
): RoanActionResult & { project?: RoanProjectOption } {
  if (!res.ok) {
    return {
      ok: false,
      errorCode: res.errorCode,
      errorMsg:
        res.status === 422
          ? translateMain(
              'roan.useUpTo32CharactersWithoutSlashesOr',
              'Use up to 32 characters without slashes (/) or line breaks'
            )
          : res.errorMsg
    }
  }
  return { ok: true, project: res.data }
}

export function registerProjectHandlers(): void {
  ipcMain.handle('roan:automation', (_event, request: AutomationRequest) =>
    requestAutomation(request)
  )
  ipcMain.handle('roan:listProjects', async () => {
    const [res, dispatchToolsSupported] = await Promise.all([
      listProjects(),
      supportsDispatchTools().catch(() => false)
    ])
    if (!res.ok) {
      return { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
    }
    return { ok: true, projects: res.data?.projects ?? [], dispatchToolsSupported }
  })

  ipcMain.handle(
    'roan:createProject',
    async (_event, rawName: string, rawOptions?: RoanCreateProjectOptions) => {
      const name = typeof rawName === 'string' ? rawName.trim() : ''
      if (!name) {
        return {
          ok: false,
          errorCode: 'EMPTY_PROJECT_NAME',
          errorMsg: translateMain('roan.enterAProjectName', 'Enter a project name')
        }
      }
      let options: RoanCreateProjectOptions | undefined
      if (rawOptions && typeof rawOptions === 'object') {
        const adapter = rawOptions.defaultAdapter ?? ''
        if (adapter !== '' && adapter !== 'claude_code' && adapter !== 'codex') {
          return {
            ok: false,
            errorCode: 'BAD_ADAPTER',
            errorMsg: translateMain('roan.unsupportedExecutor', 'Unsupported executor')
          }
        }
        options = { defaultAdapter: adapter }
      }
      return createProjectResult(await createProject(name, options))
    }
  )

  ipcMain.handle('roan:addProjectRepo', async (_event, rawProject: string, rawRepo: string) => {
    const project = typeof rawProject === 'string' ? rawProject.trim() : ''
    const repo = typeof rawRepo === 'string' ? rawRepo.trim() : ''
    if (!project || !repo) {
      return {
        ok: false,
        errorCode: 'BAD_REQUEST',
        errorMsg: translateMain('roan.missingProjectOrRepository', 'Missing project or repository')
      }
    }
    const res = await addProjectRepo(project, repo)
    return res.ok ? { ok: true } : { ok: false, errorCode: res.errorCode, errorMsg: res.errorMsg }
  })
}
