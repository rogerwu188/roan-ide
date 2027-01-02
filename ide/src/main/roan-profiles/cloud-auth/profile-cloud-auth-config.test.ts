import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'
import { installFakeAppEnvironment } from '../../../../config/scripts/test-runtime/environment/vitest-host-ports-setup'
import { hasAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { mainI18n, setMainResourceLanguage } from '../../i18n/main-translate'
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
  const originalLanguage = mainI18n.language
  beforeAll(async () => {
    await setMainResourceLanguage('zh')
  })
  afterAll(async () => {
    await setMainResourceLanguage(originalLanguage)
  })
  afterEach(() => installFakeAppEnvironment())

  it('refuses dev auth, plaintext sessions and HTTP endpoints in a packaged host', () => {
    installFakeAppEnvironment({ isPackaged: () => true })

    expect(isRoanCloudDevAuthEnabled(DEV_OVERRIDES)).toBe(false)
    expect(allowsPlaintextRoanCloudSession(DEV_OVERRIDES)).toBe(false)
    expect(getRoanCloudAuthConfig(DEV_OVERRIDES)).toEqual({
      configured: false,
      setupMessage: 'ROAN IDE 请使用调度中心登录。'
    })
    expect(getRoanPushGatewayUrl({ ROAN_PUSH_GATEWAY_URL: 'http://127.0.0.1:9000' })).toBe('')
    // ROAN: Orca 云端账号接口不存在，打包后也保持未配置（登录只走调度中心网页授权）。
    expect(getRoanCloudAuthConfig({})).toEqual({
      configured: false,
      setupMessage: 'ROAN IDE 请使用调度中心登录。'
    })
  })

  it('keeps cloud sign-in disabled even with development overrides', () => {
    installFakeAppEnvironment({ isPackaged: () => false })

    expect(isRoanCloudDevAuthEnabled(DEV_OVERRIDES)).toBe(false)
    expect(allowsPlaintextRoanCloudSession(DEV_OVERRIDES)).toBe(true)
    expect(getRoanCloudAuthConfig(DEV_OVERRIDES)).toEqual({
      configured: false,
      setupMessage: 'ROAN IDE 请使用调度中心登录。'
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
    ).toEqual({
      configured: false,
      setupMessage: 'ROAN IDE 请使用调度中心登录。'
    })
  })

  it('reads as unpackaged when no app environment is installed, as a bare Node import did', () => {
    // Test setup installs a fake environment, and there is no uninstall API.
    Reflect.deleteProperty(globalThis, Symbol.for('roan.host.appEnvironment'))
    expect(hasAppEnvironment()).toBe(false)

    expect(isRoanCloudDevAuthEnabled(DEV_OVERRIDES)).toBe(false)
    expect(getRoanCloudAuthConfig({})).toMatchObject({ configured: false })
  })
})
