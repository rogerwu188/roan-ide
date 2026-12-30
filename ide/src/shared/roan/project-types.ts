import type { AutomationApi } from './automations'
import type { RoanActionResult } from './auth-types'

export type RoanProjectOption = {
  my_role?: 'owner' | 'member'
  project?: string
  key?: string
  name?: string
  default_branch?: string
  display_name?: string
  default_repo?: string
  default_base_ref?: string
  repos?: string[]
  [key: string]: unknown
}

/** 项目执行器（ProjectPrefs.default_adapter）：'' 自动，claude_code 只用 Claude，codex 只用 GPT。 */
export type RoanProjectAdapter = '' | 'claude_code' | 'codex'

export type RoanCreateProjectOptions = {
  defaultAdapter?: RoanProjectAdapter
}

export type RoanProjectApi = {
  automation: AutomationApi
  listProjects(): Promise<
    RoanActionResult & { projects?: RoanProjectOption[]; dispatchToolsSupported?: boolean }
  >
  createProject(
    name: string,
    options?: RoanCreateProjectOptions
  ): Promise<RoanActionResult & { project?: RoanProjectOption }>
  /** POST /v1/projects/{name}/repos：给项目关联一个仓库。 */
  addProjectRepo(project: string, repo: string): Promise<RoanActionResult>
}
