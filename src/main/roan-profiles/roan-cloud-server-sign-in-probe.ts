import { mainSessionFetch } from '../network/main-session-fetch'
import type { RoanCloudAuthConfig } from './cloud-auth/profile-cloud-auth-config'

const PROBE_TIMEOUT_MS = 10_000

/** Whether ROAN IDE Cloud accepts server sign-ins; checked before any browser opens because a
 * browser-side `unauthorized_client` never reaches the host. */
export type RoanServerSignInProbe = (
  config: Pick<RoanCloudAuthConfig, 'apiBaseUrl'>,
  clientId: string
) => Promise<boolean>

export async function probeRoanServerSignIn(
  config: Pick<RoanCloudAuthConfig, 'apiBaseUrl'>,
  clientId: string
): Promise<boolean> {
  const url = new URL(
    `/v1/desktop/auth/clients/${encodeURIComponent(clientId)}`,
    `${config.apiBaseUrl}/`
  )
  let response: Response
  try {
    response = await mainSessionFetch(url, { signal: AbortSignal.timeout(PROBE_TIMEOUT_MS) })
  } catch {
    throw new Error("Couldn't reach ROAN IDE Cloud. Check this server's network and try again.")
  }
  await response.body?.cancel().catch(() => {})
  if (response.status === 200) {
    return true
  }
  if (response.status === 404) {
    return false
  }
  throw new Error(`ROAN IDE Cloud answered ${response.status}. Try again in a moment.`)
}
