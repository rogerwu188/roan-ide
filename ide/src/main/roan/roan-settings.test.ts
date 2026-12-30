import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { readRoanSettings, ROAN_SETTINGS_FILE, writeRoanSettings } from './roan-settings'

const state = vi.hoisted(() => ({ dir: '' }))
vi.mock('electron', () => ({ app: { getPath: () => state.dir } }))

beforeEach(() => {
  state.dir = mkdtempSync(join(tmpdir(), 'roan-settings-'))
})

afterEach(() => {
  rmSync(state.dir, { recursive: true, force: true })
})

function stored(value: unknown): void {
  writeFileSync(join(state.dir, ROAN_SETTINGS_FILE), JSON.stringify(value))
}

it('checks for updates by default', () => {
  expect(readRoanSettings().autoUpdateEnabled).toBe(true)
})

it('does not take the false an earlier version saved by itself for a choice', () => {
  stored({ baseUrl: 'https://agents.example.test', autoUpdateEnabled: false })
  expect(readRoanSettings().autoUpdateEnabled).toBe(true)
  expect(writeRoanSettings({ lastProject: 'demo' }).autoUpdateEnabled).toBe(true)
  expect(readRoanSettings().autoUpdateChosen).toBe(false)
})

it('keeps the switch where the user put it', () => {
  writeRoanSettings({ autoUpdateEnabled: false })
  expect(readRoanSettings().autoUpdateEnabled).toBe(false)
  writeRoanSettings({ lastProject: 'demo' })
  expect(readRoanSettings().autoUpdateEnabled).toBe(false)
  writeRoanSettings({ autoUpdateEnabled: true })
  expect(readRoanSettings().autoUpdateEnabled).toBe(true)
})
