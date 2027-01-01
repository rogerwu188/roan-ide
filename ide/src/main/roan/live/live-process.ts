import { dirname } from 'node:path'
import { nodeModeEnv } from '../../../shared/runtime/install-sibling-require'
import { getForkedChildEntryPath } from '../../worker-threads/forked-child-entry-path'
import { spawnManagedProviderProcess } from '../../provider-process/managed-provider-process'
import type { claudeLiveRecovery } from './claude-live-recovery'
import type { LiveSetup } from './live-protocol'
import { trackLiveWait } from './live-wait'

export function spawnLiveProcess(
  setup: LiveSetup,
  signal: AbortSignal,
  env: Record<string, string>,
  options: Parameters<typeof spawnManagedProviderProcess>[1],
  chatSessionId: string,
  recovery?: ReturnType<typeof claudeLiveRecovery>
) {
  signal.throwIfAborted()
  const entry = getForkedChildEntryPath('example-project-channel.js')
  const inheritedEnv = nodeModeEnv({
    SystemRoot: process.env.SystemRoot,
    PATH: process.env.PATH,
    HOME: process.env.HOME,
    USERPROFILE: process.env.USERPROFILE,
    NODE_EXTRA_CA_CERTS: process.env.NODE_EXTRA_CA_CERTS,
    ROAN_AGENT_SESSION_ID: env.ROAN_AGENT_SESSION_ID,
    ROAN_AGENT_SESSION_SPAWN_TOKEN: env.ROAN_AGENT_SESSION_SPAWN_TOKEN
  })
  const managed = spawnManagedProviderProcess(
    { command: process.execPath, args: [entry], cwd: dirname(process.execPath) },
    {
      ...options,
      allowHost: false,
      inheritedEnv,
      onStderrLine: (line, cut): boolean =>
        (!cut && recovery?.capture(line, progress.prefix, write)) ||
        progress.capture(line, cut) ||
        options.onStderrLine?.(line, cut) ||
        false
    }
  )
  const write = (line: string) => {
    if (managed.child.stdin.writable) {
      managed.child.stdin.write(line)
    }
  }
  const progress = trackLiveWait(chatSessionId, write)
  // The first record is private to this pipe. It never enters the provider's argv or environment.
  managed.child.stdin.write(`${JSON.stringify({ ...setup, progressToken: progress.prefix })}\n`)
  const close = () => {
    void managed.close().catch(() => {})
  }
  signal.addEventListener('abort', close, { once: true })
  managed.onExit(() => {
    progress.dispose()
    signal.removeEventListener('abort', close)
  })
  return managed
}
