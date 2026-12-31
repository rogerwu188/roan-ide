import { getRoanAuthState, roanAuthIsConnected, useRoanAuth } from '../roan/roan-auth-state'
import {
  LOCAL_EXECUTION_HOST_ID,
  type ExecutionHostId
} from '../../../../shared/execution-host/execution-host'

export function readRoanCloudSignedOut(hostId: ExecutionHostId = LOCAL_EXECUTION_HOST_ID): boolean {
  return hostId === LOCAL_EXECUTION_HOST_ID && !roanAuthIsConnected(getRoanAuthState().status)
}

export function useRoanCloudSignedOut(hostId: ExecutionHostId = LOCAL_EXECUTION_HOST_ID): boolean {
  const { status } = useRoanAuth()
  return hostId === LOCAL_EXECUTION_HOST_ID && !roanAuthIsConnected(status)
}

export function useRoanCloudNeedsSignIn(): boolean {
  return useRoanCloudSignedOut()
}
