// Run with Node 24. No Electron, user settings, keychain or network.
import { strict as assert } from 'node:assert'
import { test } from 'node:test'
import { poolSelected, poolLaunchEnabled } from '../src/shared/roan/pool-selection.ts'
import {
  desktopPoolAccount,
  installPoolReader
} from '../src/main/roan/roan-pool-launch.ts'

const local = { launch: { location: { executionHostId: 'local', wslDistro: null } } }

test('only explicit true overrides a native selection, independently for each provider', () => {
  for (const value of [undefined, false, null, 'true', 1]) {
    const settings = { roanPoolClaudeEnabled: value, roanPoolCodexEnabled: value }
    for (const provider of ['claude', 'codex']) {
      assert.equal(poolSelected(settings, provider), false)
      assert.equal(poolLaunchEnabled(settings, provider, true), false)
    }
  }
  const claude = { roanPoolClaudeEnabled: true }
  const codex = { roanPoolCodexEnabled: true }
  assert.equal(poolLaunchEnabled(claude, 'claude', false), true)
  assert.equal(poolLaunchEnabled(claude, 'codex', false), false)
  assert.equal(poolLaunchEnabled(codex, 'claude', false), false)
  assert.equal(poolLaunchEnabled(codex, 'codex', false), true)
})

test('remote, WSL and unknown launches never consult the desktop reader', async () => {
  installPoolReader(async () => assert.fail('unexpected desktop account access'))
  for (const input of [
    {},
    { launch: { location: { executionHostId: 'ssh:test', wslDistro: null } } },
    { launch: { location: { executionHostId: 'local', wslDistro: 'Test' } } },
    { launch: { location: { executionHostId: 'local' } } }
  ]) {
    for (const provider of ['claude', 'codex']) {
      assert.equal(await desktopPoolAccount(provider, input, false), null)
    }
  }
})

test('switching affects the next launch and never supplies custom commands', async () => {
  const settings = { roanPoolClaudeEnabled: true, roanPoolCodexEnabled: true }
  const account = { baseUrl: 'https://example.invalid', key: 'mock' }
  installPoolReader(async (provider, custom) =>
    poolLaunchEnabled(settings, provider, custom) ? account : null
  )
  for (const provider of ['claude', 'codex']) {
    await assert.rejects(desktopPoolAccount(provider, local, true))
    assert.equal(await desktopPoolAccount(provider, local, false), account)
  }
  settings.roanPoolClaudeEnabled = false
  assert.equal(await desktopPoolAccount('claude', local, false), null)
  assert.equal(await desktopPoolAccount('claude', local, true), null)
  assert.equal(await desktopPoolAccount('codex', local, false), account)
})
