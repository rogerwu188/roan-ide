/** ROAN IDE's Claude status hooks as a plugin folder, for a Claude whose config folder ROAN IDE never hooked. */
export const CLAUDE_HOOK_PLUGIN_DIR_ENV = 'ROAN_CLAUDE_HOOK_PLUGIN_DIR'

export const CLAUDE_HOOK_PLUGIN_NAME = 'roan-status-hooks'

// Base64 of the fixed `$ProgressPreference='SilentlyContinue'; ` lead every ROAN IDE -EncodedCommand hook starts with.
const ROAN_ENCODED_HOOK_LEAD =
  'JABQAHIAbwBnAHIAZQBzAHMAUAByAGUAZgBlAHIAZQBuAGMAZQA9ACcAUwBpAGwAZQBuAHQAbAB5AEMAbwBuAHQAaQBuAHUAZQAnADsA'

/** Matches any ROAN IDE-managed hook command in a settings file: script paths with either separator (JSON-escaped), the native .exe, encoded PowerShell. */
export const CLAUDE_MANAGED_HOOK_COMMAND_PATTERN = String.raw`\.roan.{1,2}agent-hooks|roan-agent-hook\.exe|-EncodedCommand ${ROAN_ENCODED_HOOK_LEAD}`
