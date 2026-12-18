import { ROAN_AGENT_SESSION_ID_ENV } from '../../../../shared/agent-session/lifecycle/launch/agent-session-caller-env'
import { CLAUDE_HOOK_PLUGIN_DIR_ENV } from '../../../../shared/agent-hook-listener/providers/claude/claude-hook-plugin'
import { ROAN_STRUCTURED_SESSION_ENV } from '../../../../shared/agent-launch/environment/structured-session-marker'
import {
  ROAN_SCRUB_SAFE_LAUNCH_ENV,
  ROAN_SCRUB_SAFE_PANE_ENV
} from '../../../../shared/agent-hook-listener/transport/agent-hook-scrub-safe-env'

export const AGENT_HOOK_RUNTIME_ENV_KEYS = [
  'ROAN_AGENT_HOOK_PORT',
  'ROAN_AGENT_HOOK_TOKEN',
  'ROAN_AGENT_HOOK_ENV',
  'ROAN_AGENT_HOOK_VERSION',
  'ROAN_AGENT_HOOK_TRANSPORT',
  'ROAN_AGENT_HOOK_ENDPOINT',
  CLAUDE_HOOK_PLUGIN_DIR_ENV,
  // Remove the reverted inherited path still present in older PTYs (#2778).
  'ROAN_CLAUDE_AGENT_STATUS_SETTINGS'
] as const

export const AGENT_PANE_HOOK_ENV_KEYS = [
  'ROAN_PANE_KEY',
  'ROAN_TAB_ID',
  'ROAN_WORKTREE_ID',
  'ROAN_AGENT_LAUNCH_TOKEN',
  ROAN_SCRUB_SAFE_PANE_ENV,
  ROAN_SCRUB_SAFE_LAUNCH_ENV,
  ...AGENT_HOOK_RUNTIME_ENV_KEYS
] as const

// Inherited structured-session IDs would make every pane claim the parent orchestration caller.
export const ROAN_AGENT_SESSION_CALLER_ENV_KEYS = [
  ROAN_AGENT_SESSION_ID_ENV,
  ROAN_STRUCTURED_SESSION_ENV
] as const
