import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { getRoanAuthState, roanAuthIsConnected } from './roan-auth-state'
import { getRoanUiState, roanUi, subscribeRoanUi } from './roan-ui-state'

export function sharingAccount(status = getRoanAuthState().status): string | null {
  return status?.me && roanAuthIsConnected(status)
    ? JSON.stringify([status.baseUrl, status.me.email || status.me.name])
    : null
}

let login: Promise<boolean> | null = null

export function signInForSharing(force = false): Promise<boolean> {
  if (login) {
    return login
  }
  const before: RoanAuthStatus | null = getRoanAuthState().status
  if (!force && sharingAccount(before)) {
    return Promise.resolve(true)
  }
  if (!window.api?.roan) {
    return Promise.resolve(false)
  }
  login = new Promise<boolean>((resolve) => {
    const off = subscribeRoanUi(() => {
      if (getRoanUiState().loginOpen) {
        return
      }
      off()
      login = null
      const after = getRoanAuthState().status
      resolve(
        after !== before &&
          roanAuthIsConnected(after) &&
          (!sharingAccount(before) || sharingAccount(before) === sharingAccount(after))
      )
    })
    roanUi.openLogin()
  })
  return login
}

/** Only the original account may resume a pending operation after authorization. */
export async function runSharingAction<T extends { status: string }>(
  run: () => Promise<T>
): Promise<T | { status: 'reconnect-required' }> {
  if (!(await signInForSharing())) {
    return { status: 'reconnect-required' }
  }
  const account = sharingAccount()
  const result = await run()
  if (
    result.status === 'reconnect-required' &&
    account === sharingAccount() &&
    (await signInForSharing(true)) &&
    account === sharingAccount()
  ) {
    return run()
  }
  return result
}
