import { afterEach, describe, expect, it } from 'vitest'
import { installFakeAppEnvironment } from '../../../../config/scripts/test-runtime/environment/vitest-host-ports-setup'
import { hasAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import {
  allowsPlaintextRoanCloudSession,
  getRoanCloudAuthConfig,
  getRoanPushGatewayUrl,
  isRoanCloudDevAuthEnabled
} from './profile-cloud-auth-config'

const DEV_OVERRIDES = {
  ROAN_CLOUD_API_URL: 'http://127.0.0.1:8787',
  ROAN_CLOUD_CLIENT_ID: 'local-client',
  ROAN_CLOUD_DEV_AUTH: '1',
  ROAN_CLOUD_ALLOW_PLAINTEXT_SESSION: '1'
}

describe('ROAN IDE cloud auth config read from the installed app environment', () => {
  afterEach(() => installFakeAppEnvironment())

  it('refuses dev auth, plaintext sessions and HTTP endpoints in a packaged host', () => {
    installFakeAppEnvironment({ isPackaged: () => true })

    expect(isRoanCloudDevAuthEnabled(DEV_OVERRIDES)).toBe(false)
    expect(allowsPlaintextRoanCloudSession(DEV_OVERRIDES)).toBe(false)
    expect(getRoanCloudAuthConfig(DEV_OVERRIDES)).toEqual({
      configured: false,
      setupMessage: 'ROAN IDE Cloud sign-in is not configured for this build.'
    })
    expect(getRoanPushGatewayUrl({ ROAN_PUSH_GATEWAY_URL: 'http://127.0.0.1:9000' })).toBe(
      'https://agents.roan.life'
    )
    expect(getRoanCloudAuthConfig({})).toMatchObject({
      configured: true,
      config: { apiBaseUrl: 'https://agents.roan.life', clientId: 'roan-desktop' }
    })
  })

  it('allows the dev overrides in an unpackaged host', () => {
    installFakeAppEnvironment({ isPackaged: () => false })

    expect(isRoanCloudDevAuthEnabled(DEV_OVERRIDES)).toBe(true)
    expect(allowsPlaintextRoanCloudSession(DEV_OVERRIDES)).toBe(true)
    expect(getRoanCloudAuthConfig(DEV_OVERRIDES)).toMatchObject({
      configured: true,
      config: { apiBaseUrl: 'http://127.0.0.1:8787', clientId: 'local-client' }
    })
    expect(getRoanCloudAuthConfig({})).toMatchObject({ configured: false })
  })

  it('ignores ROAN_CLOUD_* env overrides in a packaged managed host', () => {
    installFakeAppEnvironment({ isPackaged: () => true })

    expect(
      getRoanCloudAuthConfig(
        {
          ROAN_CLOUD_API_URL: 'https://spoofed.example.com',
          ROAN_CLOUD_CLIENT_ID: 'spoofed-client'
        },
        true,
        true
      )
    ).toMatchObject({
      configured: true,
      config: {
        apiBaseUrl: 'https://agents.roan.life',
        authorizeEndpoint: 'https://agents.roan.life/v1/desktop/auth/authorize',
        clientId: 'roan-desktop'
      }
    })
  })

  it('reads as unpackaged when no app environment is installed, as a bare Node import did', () => {
    // Test setup installs a fake environment, and there is no uninstall API.
    Reflect.deleteProperty(globalThis, Symbol.for('roan.host.appEnvironment'))
    expect(hasAppEnvironment()).toBe(false)

    expect(isRoanCloudDevAuthEnabled(DEV_OVERRIDES)).toBe(true)
    expect(getRoanCloudAuthConfig({})).toMatchObject({ configured: false })
  })
})
