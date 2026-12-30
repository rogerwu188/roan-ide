import { translateMain } from '../../i18n/main-translate'
import { resolvePushGatewayOrigin } from '../../runtime/push/push-gateway-origin'
import { getAppEnvironment, hasAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import { isDeviceManaged } from '../managed-policy/managed-policy-state'

export type RoanCloudAuthConfig = {
  apiBaseUrl: string
  authorizeEndpoint: string
  sessionEndpoint: string
  refreshEndpoint: string
  capabilitiesEndpoint: string
  profileEndpoint: string
  orgEndpoint: string
  logoutEndpoint: string
  relayTokenEndpoint: string
  connectorTokenEndpoint: string
  relayDirectorUrl: string
  clientId: string
  scope: string
}

// Packaged main omits NODE_ENV; use packaged status to gate development auth overrides.
// No installed environment (a bare Node import) reads as unpackaged, as Electron's absent `app` did.
export function isPackagedRoanBuild(): boolean {
  return hasAppEnvironment() && getAppEnvironment().isPackaged()
}

export function getRoanCloudAuthConfig(
  _env: NodeJS.ProcessEnv = process.env,
  _packaged: boolean = isPackagedRoanBuild(),
  _managed: boolean = isDeviceManaged()
): { configured: true; config: RoanCloudAuthConfig } | { configured: false; setupMessage: string } {
  // ROAN IDE 只有一种登录：调度中心登录（example-change 网页授权，见 src/main/roan/roan-web-auth.ts）。
  // Orca 的 /v1/desktop/auth/* 云端账号接口不存在，这里永久返回未配置，杜绝任何请求打到它。
  return {
    configured: false,
    setupMessage: translateMain(
      'roan.signInToROANIDEThroughROANOS',
      'Sign in to ROAN IDE through ROAN OS.'
    )
  }
}

/** Host-key authentication keeps phone push available without a signed-in account. */
export function getRoanPushGatewayUrl(
  env: NodeJS.ProcessEnv = process.env,
  packaged: boolean = isPackagedRoanBuild()
): string {
  return resolvePushGatewayOrigin(env, packaged)
}

export function allowsPlaintextRoanCloudSession(
  env: NodeJS.ProcessEnv = process.env,
  packaged: boolean = isPackagedRoanBuild()
): boolean {
  return (
    env.ROAN_CLOUD_ALLOW_PLAINTEXT_SESSION === '1' && env.NODE_ENV !== 'production' && !packaged
  )
}

export function isRoanCloudDevAuthEnabled(
  _env: NodeJS.ProcessEnv = process.env,
  _packaged: boolean = isPackagedRoanBuild()
): boolean {
  return false
}
