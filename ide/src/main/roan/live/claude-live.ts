import type { ClaudeControlSurface } from '../../claude/sdk-transport/claude-agent-sdk-control-requests'
import type { PromptCatalog } from './local-prompt'
import type { CanUseTool } from '@anthropic-ai/claude-agent-sdk'
import type { ClaudeStructuredSdkOptions } from '../../claude/structured/launch/claude-structured-launch-types'
import type { SessionMcpTools } from '../../mcp-servers/session-mcp-tools'
import { liveToolHosts, sdkToolServer } from './live-tools'
import { livePermissions } from './approval'
import { spawnLiveProcess } from './live-process'
import type { LiveAccess } from './live-source'
import { liveModelLabel } from '../../../shared/roan/live-model-label'

export type ClaudeLiveLaunch = {
  access: LiveAccess
  chatSessionId: string
  sessionId: string
  resume?: string
  tools: SessionMcpTools
  prompts?: PromptCatalog
  instructions: string
  readOnly: boolean
  toolFree: boolean
}

export async function prepareClaudeLive(
  live: ClaudeLiveLaunch,
  cwd: string,
  env: Record<string, string>,
  options: ClaudeStructuredSdkOptions,
  ask: CanUseTool | undefined
) {
  const lifetime = new AbortController()
  const signal = AbortSignal.any([live.access.signal, lifetime.signal])
  const permissionMode =
    options.permissionMode ??
    (Object.hasOwn(options.extraArgs ?? {}, 'dangerously-skip-permissions')
      ? 'bypassPermissions'
      : 'default')
  const permissions = livePermissions(ask, signal, permissionMode)
  const hosts = liveToolHosts({ ...live, cwd, env, signal })
  const servers = Object.fromEntries(
    hosts
      .slice(0, 16)
      .map((host) => [host.name, sdkToolServer(host, permissions, live.access.check)])
  )
  const setup = await live.access.start({
    adapter: 'claude_code',
    sessionId: live.sessionId,
    chatSessionId: live.chatSessionId,
    resume: live.resume,
    model: options.model,
    effort: options.effort,
    instructions: live.instructions
  })
  setup.worktree = cwd
  setup.prompts = live.prompts
  if (setup.claude) {
    setup.claude.permissionMode = permissionMode
    setup.claude.servers = Object.keys(servers)
    setup.claude.modelNames = setup.claude.catalog.models.map((id) => liveModelLabel('claude', id))
  }
  let spawned = false
  const cleanup = () => {
    if (lifetime.signal.aborted) {
      return
    }
    lifetime.abort()
    permissions.clear()
    if (!spawned) {
      void live.access.release(setup.id)
    }
  }
  return {
    options: {
      ...options,
      tools: [],
      settingSources: [],
      strictMcpConfig: true,
      mcpServers: servers,
      mcpServersDelivery: 'initialize' as const
    },
    canUseTool: permissions.canUseTool,
    permissionControls(controls: ClaudeControlSurface) {
      return {
        localToolPermissions: true as const,
        async setPermissionMode(...args: Parameters<typeof controls.setPermissionMode>) {
          await controls.setPermissionMode(...args)
          permissions.setMode(args[0])
        }
      }
    },
    clear: permissions.clear,
    cleanup,
    spawn: (policy: Parameters<typeof spawnLiveProcess>[3]) => {
      if (spawned) {
        throw new Error('Duplicate live launch')
      }
      const managed = spawnLiveProcess(setup, signal, env, policy, live.chatSessionId)
      spawned = true
      managed.onExit(cleanup)
      return managed
    }
  }
}
