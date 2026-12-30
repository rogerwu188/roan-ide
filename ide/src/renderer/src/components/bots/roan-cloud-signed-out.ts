// Whether a bot's ROAN IDE Cloud features wait on this window's ROAN IDE sign-in.
import { useAppStore } from '@/store'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { useBotHostConnectorStatus } from '@/lib/bot-catalog'
import { roanCloudNeedsSignIn } from '../../../../shared/bots/host-roan-sign-in'
import type { RoanProfileAuthStatus } from '../../../../shared/roan-profiles/roan-profiles'
import {
  LOCAL_EXECUTION_HOST_ID,
  type ExecutionHostId
} from '../../../../shared/execution-host/execution-host'

function signedOut(status: RoanProfileAuthStatus | null): boolean {
  return status?.state === 'local' || status?.state === 'reconnect-required'
}

/** `useRoanCloudSignedOut` for code outside React. */
export function readRoanCloudSignedOut(hostId: ExecutionHostId = LOCAL_EXECUTION_HOST_ID): boolean {
  return (
    hostId === LOCAL_EXECUTION_HOST_ID && signedOut(useAppStore.getState().roanProfileAuthStatus)
  )
}

/**
 * Whether ROAN IDE Cloud features of `hostId`'s bots wait on this window's sign-in. Only this computer's:
 * Sign in here signs in this desktop, never a paired server.
 */
export function useRoanCloudSignedOut(hostId: ExecutionHostId = LOCAL_EXECUTION_HOST_ID): boolean {
  return useAppStoreKey(
    'roanProfileAuthStatus',
    (roanProfileAuthStatus) =>
      hostId === LOCAL_EXECUTION_HOST_ID && signedOut(roanProfileAuthStatus)
  )
}

/**
 * Whether this computer's bots wait on its ROAN IDE sign-in: signed out, or signed in with a sign-in ROAN IDE
 * Cloud refuses (its bots.list connector status), which only signing in again fixes.
 */
export function useRoanCloudNeedsSignIn(): boolean {
  const signedOut = useRoanCloudSignedOut(LOCAL_EXECUTION_HOST_ID)
  const connector = useBotHostConnectorStatus(LOCAL_EXECUTION_HOST_ID)
  return signedOut || roanCloudNeedsSignIn(connector)
}
