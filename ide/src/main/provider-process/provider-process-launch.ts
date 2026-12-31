import { deleteEnvKeys } from '../../shared/runtime/install-sibling-require'
import { removeAppImageRuntimeEnv } from '../pty/shell-startup/appimage-terminal-env'
import { withMissingProviderExecutable } from './provider-executable-missing'
import { isDesktopAgentCommand } from '../agent-launch/preflight/desktop-agent-command'

export type ProviderProcessLaunch = {
  command: string
  args: string[]
  /** Workspace directory used by the provider process itself. */
  cwd?: string
  /** Overlay on the inherited environment. */
  env?: Record<string, string>
  /** Keys stripped after the overlay. */
  envToDelete?: readonly string[]
}

export function resolveProviderChildEnv(
  launch: Partial<Pick<ProviderProcessLaunch, 'command' | 'env' | 'envToDelete'>>,
  baseEnv: NodeJS.ProcessEnv
): NodeJS.ProcessEnv {
  const childEnv: NodeJS.ProcessEnv = { ...baseEnv }
  // Windows children keep only the first sorted alias, so an inherited `PATH` would shadow an overlaid `Path`.
  deleteEnvKeys(childEnv, [...Object.keys(launch.env ?? {}), ...(launch.envToDelete ?? [])])
  Object.assign(childEnv, launch.env)
  removeAppImageRuntimeEnv(childEnv)
  for (const key of launch.envToDelete ?? []) {
    delete childEnv[key]
  }
  // Check the final environment here so a relayed spawn has the same protection as a direct one.
  if (launch.command && isDesktopAgentCommand(launch.command, childEnv)) {
    throw withMissingProviderExecutable(new Error('The desktop executable is not an agent CLI'))
  }
  return childEnv
}
