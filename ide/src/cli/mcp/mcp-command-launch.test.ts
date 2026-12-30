import { describe, expect, it } from 'vitest'
import { prepareMcpCommandLaunch } from './mcp-command-launch'

describe('prepareMcpCommandLaunch ROAN_USER_DATA_PATH boundary', () => {
  it('preserves ROAN_USER_DATA_PATH only for opted-in structured-session launches', () => {
    const server = { command: process.execPath, args: ['server.js'], env: {} }
    const sealedBase = {
      ROAN_STRUCTURED_SESSION: '1',
      ROAN_AGENT_SESSION_ID: 'chat-1',
      ROAN_USER_DATA_PATH: '/custom/roan-profile',
      ELECTRON_RUN_AS_NODE: '1',
      ROAN_MCP_STDIO_TARGET: '{"command":"node"}'
    }

    const bridged = prepareMcpCommandLaunch(server, process.cwd(), {
      platform: 'linux',
      baseEnv: sealedBase,
      preserveUserDataPath: true
    })
    expect(bridged.env.ROAN_USER_DATA_PATH).toBe('/custom/roan-profile')
    expect(bridged.env.ROAN_AGENT_SESSION_ID).toBe('chat-1')
    expect(bridged.env.ELECTRON_RUN_AS_NODE).toBeUndefined()
    expect(bridged.env.ROAN_MCP_STDIO_TARGET).toBeUndefined()

    // Default callers (roan mcp connect / exec) and non-structured shells still strip it.
    expect(
      prepareMcpCommandLaunch(server, process.cwd(), { platform: 'linux', baseEnv: sealedBase }).env
        .ROAN_USER_DATA_PATH
    ).toBeUndefined()
    expect(
      prepareMcpCommandLaunch(server, process.cwd(), {
        platform: 'linux',
        baseEnv: { ROAN_USER_DATA_PATH: '/custom/roan-profile', ROAN_STRUCTURED_SESSION: '' },
        preserveUserDataPath: true
      }).env.ROAN_USER_DATA_PATH
    ).toBeUndefined()
  })

  it('matches structured marker and ROAN_USER_DATA_PATH case-insensitively on Windows', () => {
    const server = { command: 'C:\\node\\node.exe', args: ['server.js'], env: {} }
    const winBase = {
      roan_structured_session: '1',
      roan_user_data_path: 'C:\\Users\\alice\\AppData\\Roaming\\roan-dev',
      roan_mcp_stdio_target_0: 'chunk'
    }

    const kept = prepareMcpCommandLaunch(server, 'C:\\work', {
      platform: 'win32',
      baseEnv: winBase,
      preserveUserDataPath: true
    })
    expect(kept.env.roan_user_data_path).toBe('C:\\Users\\alice\\AppData\\Roaming\\roan-dev')
    expect(kept.env.roan_mcp_stdio_target_0).toBeUndefined()

    const overridden = prepareMcpCommandLaunch(
      { ...server, env: { ROAN_USER_DATA_PATH: 'C:\\explicit\\profile' } },
      'C:\\work',
      { platform: 'win32', baseEnv: winBase, preserveUserDataPath: true }
    )
    expect(overridden.env.ROAN_USER_DATA_PATH).toBe('C:\\explicit\\profile')
    expect(overridden.env.roan_user_data_path).toBeUndefined()
  })
})
