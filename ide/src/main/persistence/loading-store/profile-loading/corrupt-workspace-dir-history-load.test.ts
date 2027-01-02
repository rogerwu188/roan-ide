import {
  closeTestStores,
  createStore,
  testState,
  writeDataFile
} from '../../persistence-test-harness'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { rmSync, mkdtempSync } from 'node:fs'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { getDefaultPersistedState } from '../../../../shared/roan-profiles/constants'
import { buildKnownRoanWorkspaceLayouts } from '../../../../shared/worktree/visibility/ownership'

vi.mock('electron', () => ({
  app: { getPath: () => testState.dir },
  safeStorage: {
    isEncryptionAvailable: () => true,
    encryptString: (plaintext: string) => Buffer.from(plaintext, 'utf-8'),
    decryptString: (ciphertext: Buffer) => ciphertext.toString('utf-8')
  }
}))

vi.mock('../../../telemetry/client', () => ({ track: vi.fn() }))

const validLayout = { path: 'D:/old/workspaces', nestWorkspaces: true }
// JSON has no undefined; an undefined array slot is saved as null.
const corruptHistory = [
  null,
  7,
  'D:/string-entry',
  { nestWorkspaces: false },
  { path: null, nestWorkspaces: true },
  { path: 'D:/no-mode' },
  validLayout
]

function writeProfileSettings(settings: Record<string, unknown>): void {
  const defaults = getDefaultPersistedState(testState.dir)
  writeDataFile({ ...defaults, settings: { ...defaults.settings, ...settings } })
}

describe('loading a corrupt workspace directory history (#14016)', () => {
  beforeEach(() => {
    testState.dir = mkdtempSync(join(tmpdir(), 'roan-workspace-history-'))
  })

  afterEach(async () => {
    await closeTestStores()
    rmSync(testState.dir, { recursive: true, force: true })
  })

  it('salvages settings siblings before command, proxy and voice migrations', async () => {
    writeProfileSettings({
      agentCmdOverrides: 'corrupt',
      agentYoloDefaultsMigrated: false,
      sourceControlAi: null,
      httpProxyUrl: { bad: true },
      voice: { enabled: 'yes', sttModel: 1234, modelsDir: '/custom/models' },
      theme: 'dark',
      futureField: { version: 3 }
    })
    const settings = (await createStore()).getSettings()
    expect(settings.agentCmdOverrides).toEqual({})
    expect(settings.voice?.modelsDir).toBe('/custom/models')
    expect(typeof settings.voice?.sttModel).toBe('string')
    expect(settings.theme).toBe('dark')
    expect(Reflect.get(settings, 'futureField')).toEqual({ version: 3 })
    expect(settings.httpProxyUrl).toBe('')
  })

  it('drops malformed entries so worktree list/ps layouts build', async () => {
    writeProfileSettings({
      workspaceDir: 'D:/roan/workspaces',
      workspaceDirHistory: corruptHistory
    })
    const settings = (await createStore()).getSettings()

    expect(settings.workspaceDirHistory).toEqual([validLayout])
    expect(buildKnownRoanWorkspaceLayouts(settings, { path: 'D:/repos/app' })).toContainEqual(
      validLayout
    )
    expect(() =>
      buildKnownRoanWorkspaceLayouts(settings, { path: '\\\\wsl.localhost\\Ubuntu\\home\\me\\app' })
    ).not.toThrow()
  })

  it('keeps the repaired workspace directory spelling in the cleaned history', async () => {
    writeProfileSettings({
      workspaceDir: '  /srv/roan-workspaces',
      nestWorkspaces: false,
      workspaceDirHistory: corruptHistory
    })
    const settings = (await createStore()).getSettings()

    expect(settings.workspaceDir).toBe('/srv/roan-workspaces')
    expect(settings.workspaceDirHistory).toEqual([
      validLayout,
      { path: '  /srv/roan-workspaces', nestWorkspaces: false }
    ])
  })
})
