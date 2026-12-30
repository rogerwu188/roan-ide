import { recognizeAgentLaunchCommand } from '../agent-launch/startup/agent-command-line-intent'
import { SETUP_AGENT_SEQUENCE_STARTUP_COMMAND_ENV } from '../agent-launch/startup/setup-agent-sequencing'

export function isRoanAgentCommand(command: unknown): boolean {
  return (
    typeof command === 'string' &&
    recognizeAgentLaunchCommand(command, { includeHeadlessOneShot: true }) !== null
  )
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null
}

/** Never classify the bytes of a manually typed command as an IDE prompt. */
export function isRoanAgentTerminalSend(input: unknown): boolean {
  return (
    isRecord(input) &&
    Boolean(
      input.agentPrompt ||
      input.resolvedLaunchDraft ||
      input.requireAgentStatus ||
      input.requireStartupDialog
    )
  )
}

/** Only inspect IDE launch plans. Interactive terminal input never goes through this check. */
export function isRoanAgentTerminalStart(input: unknown): boolean {
  if (!isRecord(input)) {
    return false
  }
  return Boolean(
    input.agent ||
    input.agentLaunch ||
    input.startupAgent ||
    input.startupDraft ||
    input.startupPrompt ||
    input.startupLaunchConfig ||
    input.launchAgent ||
    input.launchConfig ||
    input.agentSessionEnsure ||
    input.agentSessionCreateOperationId ||
    input.resumeProviderSession ||
    (isRecord(input.telemetry) && input.telemetry.agent_kind) ||
    isRoanAgentCommand(input.command) ||
    isRoanAgentCommand(input.startupCommand) ||
    (isRecord(input.startupEnv) &&
      isRoanAgentCommand(input.startupEnv[SETUP_AGENT_SEQUENCE_STARTUP_COMMAND_ENV])) ||
    (isRecord(input.env) && isRoanAgentCommand(input.env[SETUP_AGENT_SEQUENCE_STARTUP_COMMAND_ENV]))
  )
}
