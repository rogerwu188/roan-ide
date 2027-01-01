import { toast } from 'sonner'
import { canLaunchRoanAgent, isPoolChat } from '../../../../shared/roan/execution-policy'
import { poolProviders, type PoolProvider } from '../../../../shared/roan/pool-selection'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { translate } from '@/i18n/i18n'
import { getRoanAuthState, roanAuthIsConnected } from './roan-auth-state'
import { roanUi } from './roan-ui-state'

export function hasAgentAccess(): boolean {
  return (
    typeof window === 'undefined' ||
    !window.api?.roan ||
    isWebClientLocation() ||
    canLaunchRoanAgent(getRoanAuthState().status)
  )
}

/** Keep the original action in its caller. Closing the dialog must retire it permanently. */
export async function requestAgentAccess(): Promise<boolean> {
  if (hasAgentAccess()) {
    return true
  }
  const { status } = getRoanAuthState()
  if (!roanAuthIsConnected(status)) {
    if (!(await roanUi.requestLogin())) {
      return false
    }
    const next = getRoanAuthState().status
    // A new install has no site yet. An expired login is bound to the original site and member.
    const owner = status?.reviewOwner ?? status?.resumeOwner
    if (status && owner !== null && status.baseUrl !== next?.baseUrl) {
      return false
    }
    if (owner && owner !== next?.reviewOwner) {
      return false
    }
    if (canLaunchRoanAgent(next)) {
      return true
    }
  }
  toast.error(
    translate(
      'roan.liveExecutorUnavailable',
      'Live AI is unavailable on this server. Check the connection or contact your administrator.'
    )
  )
  return false
}

export function isDesktopPoolChat(agent: string, hostId: string): boolean {
  return (
    typeof window !== 'undefined' &&
    !!window.api?.roan &&
    isPoolChat(agent, hostId, getRoanAuthState().status)
  )
}

/** Machine detection leaves pool agents out, so automatic picks must add them back. */
export function desktopPoolAgents(hostId: string): PoolProvider[] {
  const offered = getRoanAuthState().pool?.providers ?? poolProviders
  return offered.filter((agent) => isDesktopPoolChat(agent, hostId))
}
