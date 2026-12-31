import { expect, it, vi } from 'vitest'
import type { StructuredLaunchRequest } from '../../../runtime/agent-session/launch/structured-agent-launch-composition'
import { withSupportedCodexCli } from './codex-cli-installation-error'

const request: StructuredLaunchRequest = {
  identity: {
    sessionId: 'session',
    workspaceId: 'garden',
    hostId: 'local',
    agent: 'codex',
    providerHandle: null
  },
  spawnToken: 'test'
}
const launch = { command: 'codex', args: [], env: {}, envToDelete: [], cwd: '/garden' }

it('does not run the desktop executable as a version probe for a site chat', async () => {
  const read = vi.fn(async () => ({ version: '1.0.0' }))
  const live = { ...launch, command: process.execPath, live: { sessionId: 'session' } }
  const resolve = withSupportedCodexCli<typeof live>(async () => live, read)
  expect(await resolve(request)).toBe(live)
  expect(read).not.toHaveBeenCalled()
})

it('still checks a local Codex installation and records its release', async () => {
  const read = vi.fn(async () => ({ version: '1.0.0' }))
  const resolve = withSupportedCodexCli<typeof launch>(async () => launch, read)
  expect(await resolve(request)).toMatchObject({ codexVersion: '1.0.0' })
  expect(read).toHaveBeenCalledTimes(1)
})
