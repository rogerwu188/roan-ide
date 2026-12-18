import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  resolveCompatibilityCliCommand,
  resolvePackagedWindowsCompatibilityCommand
} from './runtime-compatibility'

afterEach(() => {
  vi.unstubAllEnvs()
})

describe('resolvePackagedWindowsCompatibilityCommand', () => {
  it('accepts the packaged launcher path a shared tool process publishes', () => {
    vi.stubEnv('ROAN_WINDOWS_PACKAGED_CLI_LAUNCHER', '1')
    vi.stubEnv(
      'ROAN_CLI_COMMAND',
      'C:\\Users\\alice\\AppData\\Local\\Programs\\roan\\resources\\bin\\roan.exe'
    )
    expect(resolvePackagedWindowsCompatibilityCommand()).toBe('roan')
  })

  it('accepts a POSIX roan-ide path', () => {
    vi.stubEnv('ROAN_WINDOWS_PACKAGED_CLI_LAUNCHER', '1')
    vi.stubEnv('ROAN_CLI_COMMAND', '/opt/roan-roan/roan-ide')
    expect(resolvePackagedWindowsCompatibilityCommand()).toBe('roan-ide')
  })

  it('accepts mixed-case Windows executable basenames', () => {
    vi.stubEnv('ROAN_WINDOWS_PACKAGED_CLI_LAUNCHER', '1')
    vi.stubEnv('ROAN_CLI_COMMAND', 'C:\\Program Files\\ROAN IDE\\resources\\bin\\ROAN IDE.exe')
    expect(resolvePackagedWindowsCompatibilityCommand()).toBe('roan')
  })

  it('still refuses anything that is not the ROAN IDE launcher', () => {
    vi.stubEnv('ROAN_WINDOWS_PACKAGED_CLI_LAUNCHER', '1')
    vi.stubEnv('ROAN_CLI_COMMAND', 'C:\\Tools\\roan-dev.exe')
    expect(() => resolvePackagedWindowsCompatibilityCommand()).toThrow(
      'did not provide a valid resume command'
    )
  })
})

describe('resolveCompatibilityCliCommand', () => {
  it('names a dev launcher path as roan-dev', () => {
    vi.stubEnv('ROAN_CLI_COMMAND', '/home/alice/roan/out/roan-dev')
    expect(resolveCompatibilityCliCommand()).toBe('roan-dev')
  })
})
