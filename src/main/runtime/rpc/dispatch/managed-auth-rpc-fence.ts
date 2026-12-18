import type { RoanManagedAuthGateState } from '../../../../shared/roan-profiles/roan-managed-policy'
import { getActiveManagedAuthGate } from '../../../roan-profiles/cloud-auth/active-team-capabilities'
import type { RpcEnvelopeMeta, RpcRequest, RpcResponse } from '../core'
import { errorResponse } from '../responses/rpc-response'

const MANAGED_GATE_ALLOWED_PREFIXES = ['roanAccount.']
// `status.get` is called first by `roan auth login` before `roanAccount.signIn.start`.
const MANAGED_GATE_ALLOWED_METHODS = new Set(['status.get'])

export function isRpcMethodAllowedUnderManagedGate(methodName: string): boolean {
  if (MANAGED_GATE_ALLOWED_METHODS.has(methodName)) {
    return true
  }
  return MANAGED_GATE_ALLOWED_PREFIXES.some((prefix) => methodName.startsWith(prefix))
}

export function managedAuthGateErrorMessage(gate: RoanManagedAuthGateState): string {
  switch (gate.reason) {
    case 'policy-invalid':
      return `ROAN IDE is locked because the device's organization policy is invalid (${gate.error ?? 'unknown error'}). Contact your IT administrator.`
    case 'org-switch-required':
      return 'Switch to an organization approved for this device before using ROAN IDE (`roan auth login`).'
    case 'org-mismatch':
      return 'ROAN IDE is managed by your organization. Sign in with an account belonging to an approved organization (`roan auth login`).'
    case 'offline-grace-expired':
      return 'Your organization session needs to be refreshed online. Reconnect to the internet and sign in again (`roan auth login`).'
    case 'sign-in-required':
    case undefined:
      return 'Sign in is required by your organization before using ROAN IDE (`roan auth login`).'
  }
}

export function managedAuthRpcFence(
  request: RpcRequest,
  meta: RpcEnvelopeMeta
): RpcResponse | null {
  if (isRpcMethodAllowedUnderManagedGate(request.method)) {
    return null
  }
  const gate = getActiveManagedAuthGate()
  if (!gate?.blocked) {
    return null
  }
  return errorResponse(request.id, meta, 'forbidden', managedAuthGateErrorMessage(gate))
}
