import { runProcess } from '@roan/process-host'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { probeClaudeCliVersion } from '../../claude/cli-capabilities/claude-hook-event-versions'
import { probeCodexVersion } from '../../codex/trust/hooks/codex-hook-trust-derivation'
import { createProviderSpawnSpec } from '../../provider-process/provider-process-supervisor'
import { readAgentCliVersion } from './agent-cli-version-probe'

vi.mock('@roan/process-host', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  runProcess: vi.fn(async () => ({ code: 0, stdout: '1.2.3', stderr: '' }))
}))

describe('desktop executable in an agent command', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'process',
      Object.create(process, {
        versions: { value: { ...process.versions, electron: '40.0.0' } },
        env: { value: {} }
      })
    )
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.clearAllMocks()
  })

  it('does not start the desktop for installation, Claude flag or Codex hook probes', async () => {
    const program = process.execPath
    const results = await Promise.all([
      readAgentCliVersion({ program }),
      probeClaudeCliVersion(program),
      probeCodexVersion(program)
    ])
    expect(runProcess).not.toHaveBeenCalled()
    expect(results).toEqual([{ version: null, started: false }, null, null])
  })

  it('honors the final child environment for an internal channel or a local provider', async () => {
    const command = process.execPath
    const env = { ELECTRON_RUN_AS_NODE: '1' }
    const launch = { command, args: ['channel.js'] }
    const options = { ownerExecutable: 'owner' }
    expect(createProviderSpawnSpec(launch, env, 'darwin', options).env).toEqual(env)
    expect(() =>
      createProviderSpawnSpec(
        { ...launch, envToDelete: ['ELECTRON_RUN_AS_NODE'] },
        env,
        'darwin',
        options
      )
    ).toThrow()
    await readAgentCliVersion({ program: command, env })
    await readAgentCliVersion({ program: '/local/claude' })
    expect(runProcess).toHaveBeenCalledTimes(2)
  })
})
