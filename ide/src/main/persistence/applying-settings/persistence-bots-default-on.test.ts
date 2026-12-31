import {
  closeTestStores,
  createStore,
  readPersistedState,
  testState,
  writeDataFile
} from '../persistence-test-harness'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { rmSync, mkdtempSync } from 'node:fs'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { getDefaultPersistedState } from '../../../shared/roan-profiles/constants'

vi.mock('electron', () => ({
  app: { getPath: () => testState.dir },
  safeStorage: {
    isEncryptionAvailable: () => true,
    encryptString: (plaintext: string) => Buffer.from(plaintext, 'utf-8'),
    decryptString: (ciphertext: Buffer) => ciphertext.toString('utf-8')
  }
}))

vi.mock('../../telemetry/client', () => ({ track: vi.fn() }))

// Earlier ROAN IDE versions persisted botsEnabled: false as the default, so a saved false carries no choice.
function writeProfileSettings(settings: Record<string, unknown>): void {
  const defaults = getDefaultPersistedState(testState.dir)
  const { botsEnabledDefaultedOn: _guard, botsEnabled: _setting, ...rest } = defaults.settings
  writeDataFile({ ...defaults, settings: { ...rest, ...settings } })
}

describe('Bots default-on rollout', () => {
  beforeEach(() => {
    testState.dir = mkdtempSync(join(tmpdir(), 'roan-bots-default-'))
  })

  afterEach(async () => {
    await closeTestStores()
    rmSync(testState.dir, { recursive: true, force: true })
  })

  it('is on for a fresh profile', async () => {
    const store = await createStore()
    expect(store.getSettings().botsEnabled).toBe(true)
  })

  it('turns on a pre-rollout saved false once and persists the guard', async () => {
    writeProfileSettings({ botsEnabled: false })
    const store = await createStore()
    expect(store.getSettings().botsEnabled).toBe(true)
    await store.flushPendingOrThrowAsync()
    expect(readPersistedState().settings).toMatchObject({
      botsEnabled: true,
      botsEnabledDefaultedOn: true
    })
  })

  it('keeps an opt-out made after the rollout across restarts', async () => {
    writeProfileSettings({ botsEnabled: false })
    const first = await createStore()
    first.updateSettings({ botsEnabled: false })
    await first.flushPendingOrThrowAsync()
    await closeTestStores()

    const second = await createStore()
    expect(second.getSettings().botsEnabled).toBe(false)
  })

  it('keeps a saved false once the guard is stamped', async () => {
    writeProfileSettings({ botsEnabled: false, botsEnabledDefaultedOn: true })
    const store = await createStore()
    expect(store.getSettings().botsEnabled).toBe(false)
  })

  it('opens the projects of an older version instead of the first-run guide, once', async () => {
    writeProfileSettings({ botsEnabled: false })
    const store = await createStore()
    expect(store.getOnboarding().closedAt).toEqual(expect.any(Number))
    await store.flushPendingOrThrowAsync()
    expect(readPersistedState().onboarding).toMatchObject({ outcome: 'completed' })
  })

  it('keeps the first-run guide for a new install that quit halfway', async () => {
    writeProfileSettings({ botsEnabledDefaultedOn: true })
    const store = await createStore()
    expect(store.getOnboarding().closedAt).toBeNull()
  })
})
