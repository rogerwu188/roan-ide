import { runProcess } from '@roan/process-host'
import { describe, expect, it } from 'vitest'
import { nodeModeEnv } from '../../shared/runtime/install-sibling-require'
import { supervisedPosixLaunch } from './provider-process-supervisor'

describe.skipIf(process.platform === 'win32')('legacy provider supervisor', () => {
  async function run(command: string, args: string[]) {
    const launch = supervisedPosixLaunch({ command, args }, nodeModeEnv(), { lifetime: 'one-shot' })
    const result = await runProcess({
      program: launch.command,
      args: launch.args,
      env: launch.env,
      timeoutMs: 5_000
    })
    expect(result.code).toBe(0)
    return result.stdout.trim()
  }

  it('keeps the live channel running as Node when the supervisor starts the app executable', async () => {
    expect(await run(process.execPath, ['-p', 'process.env.ELECTRON_RUN_AS_NODE'])).toBe('1')
  })

  it('keeps interpreter flags out of external agent CLIs', async () => {
    expect(await run('/bin/sh', ['-c', 'echo "$ELECTRON_RUN_AS_NODE$BUN_BE_BUN"'])).toBe('')
  })
})
