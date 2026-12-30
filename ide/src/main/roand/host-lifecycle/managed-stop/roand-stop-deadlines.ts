// Keep imports dependency-free for short-lived stop-completion commands.
export const ROAND_SHUTDOWN_DEADLINE_MS = 15_000
export const ROAND_DAEMON_RETIREMENT_TIMEOUT_MS = 5_000
export const ROAND_MANAGED_STOP_PREPARE_DEADLINE_MS = 2 * ROAND_DAEMON_RETIREMENT_TIMEOUT_MS

export const ROAND_STOP_COMPLETION_POLL_MS = 250
// Retirement precedes the shutdown deadline; budget for both plus polling slack.
export const ROAND_STOP_COMPLETION_BUDGET_MS =
  ROAND_MANAGED_STOP_PREPARE_DEADLINE_MS + ROAND_SHUTDOWN_DEADLINE_MS + 5_000
export const ROAND_STOP_COMPLETION_POLL_ATTEMPTS = Math.ceil(
  ROAND_STOP_COMPLETION_BUDGET_MS / ROAND_STOP_COMPLETION_POLL_MS
)
