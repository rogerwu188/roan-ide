import { afterEach, describe, expect, it, vi } from 'vitest'
import type * as RecoverySlotModule from '../../managed-server/activation/roand-recovery-slot'

const host = vi.hoisted((): { stopped: boolean; wakeError: Error | null } => ({
  stopped: true,
  wakeError: null
}))
vi.mock('../../managed-server/activation/roand-running-version-adoption', () => ({
  adoptRunningRoandVersion: async () => {
    throw host.wakeError
  }
}))
vi.mock('../../managed-server/activation/roand-recovery-slot', async (importOriginal) => ({
  ...(await importOriginal<typeof RecoverySlotModule>()),
  slotProvenStopped: async () => host.stopped
}))
vi.mock('../../managed-server/activation/roand-activation-record-store', () => ({
  readRoandActivationRecord: async () => record
}))

import { admitWslRoandUpdate } from './wsl-roand-update-admission'
import { RoandLaunchReadinessError } from '../../managed-server/activation/roand-active-readiness'
import { emptyRoandActivationRecord } from '../../managed-server/activation/roand-activation-record'
import {
  clearRoandUpdateFailedThisLaunch,
  recordRoandUpdateFailedThisLaunch
} from '../../managed-server/lifecycle/roand-managed-update-failure-memory'
import { getRemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'

const record = {
  ...emptyRoandActivationRecord(),
  active: '0.1.0+old',
  activatedAt: '2026-11-01T00:00:00.000Z'
}
const failureHost = { kind: 'wsl', id: 'wsl:ubuntu' } as const

function admit() {
  return admitWslRoandUpdate({
    // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: the mocked wake and stop proof never use the transport.
    slot: { host: getRemoteHostPlatform('linux-x64'), remoteHome: '/home/u' } as never,
    record,
    candidateVersion: '0.1.0+new',
    appVersion: '1.0.0',
    host: failureHost,
    intent: 'connect'
  })
}

afterEach(() => {
  clearRoandUpdateFailedThisLaunch(failureHost)
})

// A failed update this launch skips the update and wakes the incumbent to keep serving; it may be unstartable (#52171).
describe('admitting a skipped update whose incumbent cannot start', () => {
  const readinessFailure = new RoandLaunchReadinessError(
    'exited',
    'roand 0.1.0+old failed its readiness check: The ROAN IDE server does not match its launcher'
  )

  it('deploys when the incumbent is proven stopped, so the update re-plans', async () => {
    recordRoandUpdateFailedThisLaunch(failureHost, { code: 'x', reason: 'earlier failure' })
    host.wakeError = readinessFailure
    host.stopped = true
    await expect(admit()).resolves.toMatchObject({ action: 'deploy', record })
  })

  it('still fails when the incumbent may be running', async () => {
    recordRoandUpdateFailedThisLaunch(failureHost, { code: 'x', reason: 'earlier failure' })
    host.wakeError = readinessFailure
    host.stopped = false
    await expect(admit()).rejects.toBe(readinessFailure)
  })
})
