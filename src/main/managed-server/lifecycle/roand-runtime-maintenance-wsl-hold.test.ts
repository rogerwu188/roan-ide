import { EventEmitter } from 'node:events'
import { PassThrough } from 'node:stream'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RoandRemoteContext } from '../install/roand-remote-context'

const mocks = vi.hoisted(() => ({
  deployRoand: vi.fn(),
  execCommand: vi.fn(),
  spawnProcess: vi.fn(),
  listConfirmedRunningWslDistros: vi.fn(),
  readWslDistroRunningState: vi.fn()
}))

vi.mock('@roan/process-host', () => ({ spawnProcess: mocks.spawnProcess }))
vi.mock('../../ssh/remote-exec/remote-exec-command', () => ({ execCommand: mocks.execCommand }))
vi.mock('../../wsl/discovery/wsl-background-distro-gate', () => ({
  listConfirmedRunningWslDistros: mocks.listConfirmedRunningWslDistros,
  readWslDistroRunningState: mocks.readWslDistroRunningState
}))
// Unfenced probe output keeps this test independent of the fence's nonce markers.
vi.mock('../../../shared/shell/launch/posix-stdout-fence', () => ({
  buildPosixStdoutFence: (command: string) => ({ command, readStdout: (out: string) => out })
}))
vi.mock('../install/roand-remote-deploy', () => ({ deployRoand: mocks.deployRoand }))
vi.mock('../../../shared/app-lifecycle/app-environment', () => ({
  getAppEnvironment: () => ({ getVersion: () => '1.0.0' })
}))
vi.mock('../../../shared/remote-runtime/host-catalog/runtime-environments', () => ({
  redactRuntimeEnvironment: (environment: unknown) => environment
}))
vi.mock('../../roand/artifact-slots/roand-artifact-materializer', () => ({
  materializeRoandArtifact: vi.fn()
}))
vi.mock('./roand-already-active-wake', () => ({ wakeAlreadyActiveRoand: async () => false }))
vi.mock('./roand-managed-update-deferrals', () => ({
  clearManagedRoandUpdateDeferral: vi.fn(),
  recordManagedRoandUpdateDeferral: vi.fn()
}))
vi.mock('./roand-managed-runtime-context', () => ({
  isForceableRoandDeferral: () => false,
  managedRoandSlot: () => ({}),
  probeManagedRoandReadiness: async () => ({ ready: true }),
  resolveLinkedRoandContext: vi.fn()
}))
vi.mock('./roand-managed-version-gc', () => ({
  pruneManagedRoandVersions: vi.fn(),
  pruneSupersededRoandCandidates: vi.fn()
}))
vi.mock('./roand-managed-update-failure-memory', () => ({
  clearRoandUpdateFailedThisLaunch: vi.fn()
}))
vi.mock('./roand-terminal-census-client', () => ({ collectManagedTerminalCensus: vi.fn() }))
vi.mock('../activation/roand-fenced-stop', () => ({
  updateTerminalCounts: () => ({ countFirst: async () => ({}) })
}))
vi.mock('./roand-maintenance-pairing-refresh', () => ({
  refreshMaintainedRoandPairing: async () => ({ id: 'env-1' })
}))
vi.mock('./roand-managed-lifecycle', () => ({
  withManagedRoandLifecycle: vi.fn(),
  followLaunchedServerPort: vi.fn()
}))

import { runManagedRoandUpdate } from './roand-runtime-maintenance'

const WSL_PROBE =
  '5.15.0-microsoft-standard-WSL2\n0d9a2c84-3a1f-4f0e-9b7e-2c5d6e7f8a9b\npid:[4026531836]\n'

// Release is stdin EOF; the real hold script exits on it.
function fakeHoldChild() {
  const child = Object.assign(new EventEmitter(), {
    stdin: new PassThrough(),
    stdout: new PassThrough(),
    stderr: new PassThrough(),
    kill: vi.fn()
  })
  child.stdin.on('finish', () => {
    child.emit('exit', 0, null)
    child.emit('close', 0, null)
  })
  child.stdin.resume()
  setImmediate(() => child.stdout.write('ROAN_WSL_SSH_UPGRADE_READY\n'))
  return child
}

type TargetOverrides = { jumpHost?: string; proxyCommand?: string }

function contextFor(host: string, overrides: TargetOverrides): RoandRemoteContext {
  // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: runManagedRoandUpdate reads only these fields once its collaborators are mocked.
  return {
    activationRecord: {},
    serverTarget: {},
    connection: {},
    host: { os: 'linux' },
    remoteHome: '/home/u',
    target: { id: 't1', label: 'WSL', host, port: 22, username: 'u', ...overrides },
    userDataDir: '/home/u/.roan'
  } as unknown as RoandRemoteContext
}

function runUpdate(host: string, overrides: TargetOverrides = {}, signal?: AbortSignal) {
  const managed = { environment: { id: 'env-1' }, deployment: { remotePort: 1 } }
  return runManagedRoandUpdate(
    '/tmp/user-data',
    // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: only environment.id and deployment.remotePort are read.
    managed as unknown as Parameters<typeof runManagedRoandUpdate>[1],
    contextFor(host, overrides),
    { localRoandDir: '/tmp/roand', signal }
  )
}

describe('runManagedRoandUpdate WSL keep-alive', () => {
  const platform = process.platform
  let child: ReturnType<typeof fakeHoldChild> | undefined

  beforeEach(() => {
    Object.defineProperty(process, 'platform', { value: 'win32' })
    child = undefined
    mocks.execCommand.mockResolvedValue(WSL_PROBE)
    mocks.listConfirmedRunningWslDistros.mockResolvedValue(['Ubuntu'])
    mocks.readWslDistroRunningState.mockResolvedValue('running')
    mocks.spawnProcess.mockImplementation(() => (child = fakeHoldChild()))
  })

  afterEach(() => {
    Object.defineProperty(process, 'platform', { value: platform })
    vi.clearAllMocks()
  })

  it('holds a loopback WSL distro for the deploy and releases it afterwards', async () => {
    let heldDuringDeploy = false
    mocks.deployRoand.mockImplementation(async () => {
      heldDuringDeploy = child !== undefined && !child.stdin.writableEnded
      return { outcome: 'already-active', fullVersion: 'v2' }
    })

    await expect(runUpdate('localhost')).resolves.toMatchObject({ outcome: 'already-current' })

    expect(mocks.spawnProcess).toHaveBeenCalledTimes(1)
    expect(heldDuringDeploy).toBe(true)
    expect(child?.stdin.writableEnded).toBe(true)
  })

  it('releases the hold when the deploy fails', async () => {
    mocks.deployRoand.mockRejectedValue(new Error('connection closed'))

    await expect(runUpdate('127.0.0.1')).rejects.toThrow('connection closed')

    expect(child?.stdin.writableEnded).toBe(true)
  })

  it('does not probe or hold WSL for a non-loopback host', async () => {
    mocks.deployRoand.mockResolvedValue({ outcome: 'already-active', fullVersion: 'v2' })

    await expect(runUpdate('build-box.example.com')).resolves.toMatchObject({
      outcome: 'already-current'
    })

    expect(mocks.execCommand).not.toHaveBeenCalled()
    expect(mocks.spawnProcess).not.toHaveBeenCalled()
  })

  it.each([
    ['a non-Windows desktop', 'linux', {}],
    ['a jump host', 'win32', { jumpHost: 'bastion' }],
    ['a proxy command', 'win32', { proxyCommand: 'nc %h %p' }]
  ] as const)('does not probe or hold WSL through %s', async (_name, os, overrides) => {
    Object.defineProperty(process, 'platform', { value: os })
    mocks.deployRoand.mockResolvedValue({ outcome: 'already-active', fullVersion: 'v2' })

    await expect(runUpdate('localhost', overrides)).resolves.toMatchObject({
      outcome: 'already-current'
    })

    expect(mocks.execCommand).not.toHaveBeenCalled()
    expect(mocks.spawnProcess).not.toHaveBeenCalled()
  })

  it('still updates when the hold cannot be started', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    mocks.spawnProcess.mockImplementation(() => {
      throw new Error('spawn EPERM')
    })
    mocks.deployRoand.mockResolvedValue({ outcome: 'already-active', fullVersion: 'v2' })

    await expect(runUpdate('localhost')).resolves.toMatchObject({ outcome: 'already-current' })

    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining('could not keep WSL'),
      expect.anything()
    )
    warn.mockRestore()
  })

  it('fails the update when the user cancels while the hold starts', async () => {
    const cancel = new AbortController()
    mocks.execCommand.mockImplementation(async () => {
      cancel.abort(new Error('canceled'))
      throw new Error('aborted')
    })

    await expect(runUpdate('localhost', {}, cancel.signal)).rejects.toThrow('canceled')

    expect(mocks.deployRoand).not.toHaveBeenCalled()
  })
})
