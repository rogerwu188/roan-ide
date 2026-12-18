import { afterEach, describe, expect, it, vi } from 'vitest'
import { resolveProviderChildEnv } from './provider-process-launch'

describe('resolveProviderChildEnv', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  // zsh honors exported ARGV0, so agent tool shells ran host commands as `roan-ide` (#49649).
  it('keeps the AppImage runtime out of Linux provider children', () => {
    vi.spyOn(process, 'platform', 'get').mockReturnValue('linux')
    const env = resolveProviderChildEnv(
      {
        env: {
          PATH: '/home/u/.config/roan/linux-roan-cli-shim:/tmp/.mount_roanX/usr/bin:/usr/bin',
          ROAN_CLI_COMMAND: '/home/u/.config/roan/linux-roan-cli-shim/roan'
        }
      },
      {
        APPIMAGE: '/home/u/ROAN IDE.AppImage',
        APPDIR: '/tmp/.mount_roanX',
        ARGV0: 'roan-ide',
        OWD: '/home/u',
        LD_LIBRARY_PATH: '/tmp/.mount_roanX/usr/lib',
        PATH: '/usr/bin',
        HOME: '/home/u'
      }
    )

    expect(env).toEqual({
      PATH: '/home/u/.config/roan/linux-roan-cli-shim:/usr/bin',
      ROAN_CLI_COMMAND: '/home/u/.config/roan/linux-roan-cli-shim/roan',
      HOME: '/home/u'
    })
  })

  it('replaces differently-cased inherited Windows aliases', () => {
    vi.spyOn(process, 'platform', 'get').mockReturnValue('win32')
    const env = resolveProviderChildEnv(
      {
        env: {
          Path: 'C:\\Users\\u\\AppData\\Roaming\\ROAN IDE\\cli;C:\\Windows\\System32',
          AGY_CLI_DISABLE_AUTO_UPDATE: 'true'
        },
        envToDelete: ['ROAN_PANE_KEY', 'agy_cli_disable_auto_update']
      },
      {
        PATH: 'C:\\minimal\\bin',
        SYSTEMROOT: 'C:\\Windows',
        roan_pane_key: 'stale',
        agy_cli_disable_auto_update: 'false'
      }
    )

    expect(env).toEqual({
      Path: 'C:\\Users\\u\\AppData\\Roaming\\ROAN IDE\\cli;C:\\Windows\\System32',
      SYSTEMROOT: 'C:\\Windows',
      AGY_CLI_DISABLE_AUTO_UPDATE: 'true'
    })
  })
})
