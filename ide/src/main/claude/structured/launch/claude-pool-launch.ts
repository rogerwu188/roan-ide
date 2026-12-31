import {
  CLAUDE_APPLY_FLAG_SETTINGS_CONTROL,
  type ClaudeCliFlagCheck
} from '../../cli-capabilities/claude-cli-flag-support'
import { projectContext } from '../../../roan/live/context'
import type { LiveAccess } from '../../../roan/live/live-source'
import { linkedSkillsSection } from '../../../native-chat/native-chat-skill-roots'
import { withSessionMcpToolsEnv } from '../../../mcp-servers/session-mcp-tools'
import type { StructuredAgentLaunchPartResolver } from '../../../runtime/agent-session/launch/structured-agent-launch-composition'
import type { AgentSessionRewindFork } from '../../../../shared/agent-session/lifecycle/rewind/agent-session-rewind'
import { agentSessionProviderHandleKey } from '../../../../shared/agent-session/lifecycle/provider-handles/agent-session-provider-handle-encoding'
import { claudeStructuredPermissionOptions } from './claude-structured-permission-options'
import type {
  ClaudeStructuredLaunch,
  ClaudeStructuredSdkOptions
} from './claude-structured-launch-types'

// Effort is supplied when the site starts a session. The live protocol supports
// model changes, but cannot replay the SDK's local flag writes after a model pick.
export const poolCliFlag: ClaudeCliFlagCheck = async (flag) =>
  flag.option === CLAUDE_APPLY_FLAG_SETTINGS_CONTROL.option ? 'unsupported' : 'supported'

export async function poolLaunch(
  basis: Parameters<StructuredAgentLaunchPartResolver<ClaudeStructuredLaunch>>[0],
  access: LiveAccess,
  cwd: string,
  home: string,
  providerSessionId: string,
  head: Parameters<typeof agentSessionProviderHandleKey>[0] | null,
  fork: AgentSessionRewindFork | null | undefined,
  baseOptions: ClaudeStructuredSdkOptions
) {
  const linked = await basis.linkedSkills()
  const instructions = await basis.instructions(linkedSkillsSection(linked.projects, []))
  const context = await projectContext(cwd, 'claude', access.signal, instructions, home)
  const tools = await basis.toolServers(false)
  return {
    launch: {
      appBoundGrants: true as const,
      live: {
        access,
        prompts: context.prompts,
        tools,
        chatSessionId: basis.record.sessionId,
        sessionId: providerSessionId,
        resume: fork?.sourceSessionId ?? head?.nativeId,
        instructions: context.instructions,
        readOnly: !!basis.readOnly,
        toolFree: basis.toolFree
      },
      pathToClaudeCodeExecutable: process.execPath,
      options: {
        ...baseOptions,
        ...claudeStructuredPermissionOptions(basis.permissionMode ?? 'ask'),
        sessionId: providerSessionId
      },
      providerSessionId,
      claudeConfigDir: home,
      resumesTranscript: !!head,
      resumeLeafUuid: null,
      cliFlag: poolCliFlag,
      continuesChain: head?.nativeId === providerSessionId,
      readOnly: basis.readOnly,
      ...(fork && head ? { forkedFromKey: agentSessionProviderHandleKey(head) } : {})
    },
    env: withSessionMcpToolsEnv(await basis.environment(), tools),
    inheritedEnvToDelete: []
  }
}
