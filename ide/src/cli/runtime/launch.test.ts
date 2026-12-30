import type * as ChildProcess from 'node:child_process'
import { resolve } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'

const spawnMock = vi.hoisted(() =>
  vi.fn((_command: string, _args: string[], _options: { env?: NodeJS.ProcessEnv }) => ({
    once: vi.fn(),
    unref: vi.fn()
  }))
)
vi.mock('node:child_process', async (importOriginal) => ({
  ...(await importOriginal<typeof ChildProcess>()),
  spawn: spawnMock
}))

import { launchRoanApp } from './launch'

describe('launchRoanApp', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
    spawnMock.mockClear()
  })

  it('keeps the WSL bridge caller context out of the app and its terminals', () => {
    vi.stubEnv('ROAN_OPEN_COMMAND', '')
    vi.stubEnv('ROAN_APP_EXECUTABLE', '/opt/roan/roan')
    vi.stubEnv('ROAN_USER_DATA_PATH', '/tmp/roan-launch-test-profile')
    vi.stubEnv('ROAN_CLI_CWD', '/home/me/repo')
    vi.stubEnv('ROAN_CLI_WSL_DISTRO', 'Ubuntu')

    launchRoanApp()

    expect(spawnMock).toHaveBeenCalledTimes(1)
    const { env } = spawnMock.mock.calls[0][2]
    expect(env).not.toHaveProperty('ROAN_CLI_CWD')
    expect(env).not.toHaveProperty('ROAN_CLI_WSL_DISTRO')
    expect(env?.ROAN_USER_DATA_PATH).toBe(resolve('/tmp/roan-launch-test-profile'))
  })
})
