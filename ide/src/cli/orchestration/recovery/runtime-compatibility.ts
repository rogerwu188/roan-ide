import { basename } from 'node:path'
import { RuntimeClientError } from '../../runtime/connection/types'

// A packaged launcher and a shared tool process publish ROAN_CLI_COMMAND as their executable's path.
function compatibilityCommand(
  raw: string | undefined
): 'roan' | 'roan-ide' | 'roan-dev' | undefined {
  const name = basename((raw ?? '').trim().replaceAll('\\', '/'))
    .replace(/\.(exe|cmd)$/i, '')
    .toLowerCase()
  return name === 'roan' || name === 'roan-ide' || name === 'roan-dev' ? name : undefined
}

export function resolveCompatibilityCliCommand(): 'roan' | 'roan-ide' | 'roan-dev' {
  return (
    compatibilityCommand(process.env.ROAN_CLI_COMMAND) ??
    (process.platform === 'linux' ? 'roan-ide' : 'roan')
  )
}

export function resolvePackagedWindowsCompatibilityCommand(): 'roan' | 'roan-ide' | undefined {
  if (process.env.ROAN_WINDOWS_PACKAGED_CLI_LAUNCHER !== '1') {
    return undefined
  }
  const command = compatibilityCommand(process.env.ROAN_CLI_COMMAND)
  if (command === 'roan' || command === 'roan-ide') {
    return command
  }
  throw new RuntimeClientError(
    'invalid_argument',
    'The packaged ROAN IDE launcher did not provide a valid resume command. No question was created.'
  )
}

export async function flushOrchestrationStdout(): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    process.stdout.write('', (error) => {
      if (error) {
        reject(error)
      } else {
        resolve()
      }
    })
  })
}

export function isDevCliInvocation(): boolean {
  return (
    process.env.ROAN_DEV_CLI_INVOCATION === '1' ||
    (process.env.ROAN_USER_DATA_PATH?.includes('roan-dev') ?? false)
  )
}

// Linux desktop installs the app CLI as `roan-ide` (GNOME's screen reader owns `roan`), while
// ROAN IDE terminals advertise their shim via ROAN_CLI_COMMAND, dev launchers are `roan-dev`, and
// SSH/headless Node CLIs stay `roan`.
export function resolveInvokedCliCommand(): string {
  if (process.platform !== 'linux') {
    return 'roan'
  }
  const configured = process.env.ROAN_CLI_COMMAND?.trim()
  if (configured) {
    return basename(configured)
  }
  if (isDevCliInvocation()) {
    return 'roan-dev'
  }
  return process.env.ELECTRON_RUN_AS_NODE === '1' ? 'roan-ide' : 'roan'
}

// Command lines only: leaves `name:roan`, paths, `roan://`, `roan-ide` and quoted `roan` names intact.
const CLI_COMMAND_WORD = /(^|[\s`(])roan(?=\s|$)/gm
// Recovery prose may embed arbitrary user selector values (e.g. `name:my roan project`); rewrite executable positions only.
const NEXT_STEP_CLI_COMMAND_WORD = /(^|[`$']\s*|\b(?:Run|run)\s+)roan(?=\s|$)/gm

export function withInvokedCliCommand(text: string): string {
  const command = resolveInvokedCliCommand()
  return command === 'roan'
    ? text
    : text.replace(CLI_COMMAND_WORD, (_match, prefix: string) => `${prefix}${command}`)
}

export function withInvokedCliCommandInNextStep(text: string): string {
  const command = resolveInvokedCliCommand()
  return command === 'roan'
    ? text
    : text.replace(NEXT_STEP_CLI_COMMAND_WORD, (_match, prefix: string) => `${prefix}${command}`)
}

export function withInvokedCliCommandInErrorData(data: unknown): unknown {
  if (!data || typeof data !== 'object' || !('nextSteps' in data)) {
    return data
  }
  const rawSteps = (data as { nextSteps?: unknown }).nextSteps
  if (!Array.isArray(rawSteps)) {
    return data
  }
  return {
    ...data,
    nextSteps: rawSteps.map((step) =>
      typeof step === 'string' ? withInvokedCliCommandInNextStep(step) : step
    )
  }
}
