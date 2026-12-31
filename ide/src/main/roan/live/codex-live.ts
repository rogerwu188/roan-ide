import type { PromptCatalog } from './local-prompt'
import type { SessionMcpTools } from '../../mcp-servers/session-mcp-tools'
import { boundedPatch } from '../../native-chat/agent-session-timeline/provider-timeline-bounded-patch'
import { codexTools } from './codex-tools'
import { liveToolHosts } from './live-tools'
import { spawnLiveProcess } from './live-process'
import type { LiveAccess } from './live-source'

export type CodexLiveLaunch = {
  access: LiveAccess
  sessionId: string
  resume?: string
  tools: SessionMcpTools
  prompts?: PromptCatalog
  instructions?: string
  model?: string
  effort?: string
  readOnly: boolean
  toolFree: boolean
}

export async function prepareCodexLive(
  live: CodexLiveLaunch,
  cwd: string | undefined,
  env: Record<string, string>
) {
  if (!cwd) {
    throw new Error('Missing worktree')
  }
  const lifetime = new AbortController()
  const signal = AbortSignal.any([live.access.signal, lifetime.signal])
  const dispose = () => lifetime.abort()
  let id: string | undefined
  try {
    const hosts = liveToolHosts({ ...live, cwd, env, signal })
    const tools = await codexTools(hosts, cwd, signal, live.access.check, boundedPatch)
    const setup = await live.access.start({
      adapter: 'codex',
      sessionId: live.sessionId,
      instructions: live.instructions,
      resume: live.resume,
      model: live.model,
      effort: live.effort
    })
    setup.codex ??= { instructions: live.instructions ?? '' }
    setup.worktree = cwd
    setup.prompts = live.prompts
    id = setup.id
    const managed = spawnLiveProcess(
      setup,
      signal,
      env,
      { site: 'codex-app-server-teardown' },
      live.sessionId
    )
    managed.onExit(dispose)
    return { managed, ...tools, dispose }
  } catch (error) {
    dispose()
    if (id) {
      await live.access.release(id)
    }
    throw error
  }
}
