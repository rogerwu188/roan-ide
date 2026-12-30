import { getAppEnvironment } from '../../shared/app-lifecycle/app-environment'
import { botAccountSwitchBlocker } from '../bots/bot-account-switch-blocker'
import { RoanAccountService } from '../roan-profiles/roan-account-service'
import { flushUnsavedCloudSessions } from '../roan-profiles/cloud-session/profile-cloud-session-owner'
import { installRoanServerSignIn, RoanServerSignIn } from '../roan-profiles/roan-server-sign-in'
import { GoogleConnect, installGoogleConnect } from '../google/google-connect'
import type { BotController } from '../bots/bot-controller'
import type { ConnectorCloud } from '../connector-cloud/connector-cloud'
import type { RoandRelay } from './roand-relay'
import type { BackendServiceCleanup } from '../backend/service-composition'
import { roandServedProfileId } from './roand-served-profile'
import type * as RoandConnector from './roand-connector'
import { scheduleTeamPolicyRefresh } from '../roan-profiles/cloud-auth/team-policy-refresh'

/** The daemon's relay host and its ROAN IDE account, which signs the relay in and out. */
export async function installRoandRelayAndAccount(
  runtime: Parameters<typeof installRoandRoanAccount>[0],
  registerCleanup: (cleanup: BackendServiceCleanup) => void
): Promise<RoandRelay> {
  const { createRoandRelay } = await import('./roand-relay')
  const relay = createRoandRelay(registerCleanup)
  installRoandRoanAccount(runtime, relay, registerCleanup)
  return relay
}

/** The daemon's connector host, loaded on first use like its relay. */
export async function installRoandConnectorHost(
  ...args: Parameters<typeof RoandConnector.installRoandConnector>
): Promise<ReturnType<typeof RoandConnector.installRoandConnector>> {
  const { installRoandConnector } = await import('./roand-connector')
  return installRoandConnector(...args)
}

/** roand's ROAN IDE account: signed in only through a client that relays the code, never a browser here. */
export function installRoandRoanAccount(
  runtime: {
    bots: Pick<BotController, 'list'>
    serveRoanProfile: (profileId: string) => void
    getConnectorCloud: () => Pick<
      ConnectorCloud,
      'accountChanged' | 'signOutStarted' | 'signOutFinished' | 'signedIn'
    > | null
  },
  relay: Pick<RoandRelay, 'accountChanged' | 'signOutStarted'>,
  registerCleanup: (cleanup: BackendServiceCleanup) => void,
  /** The profile roand serves, chosen at startup. */
  profileId = roandServedProfileId()
): void {
  if (profileId) {
    runtime.serveRoanProfile(profileId)
  }
  const account = new RoanAccountService({
    openBrowser: async () => {
      throw new Error(
        'This server has no browser. Sign it in from a paired client or `roan auth login`.'
      )
    },
    accountBoundLinks: botAccountSwitchBlocker({
      bots: () => runtime.bots,
      profileId: () => profileId
    }),
    // A sign-out or switch on this server stops its relay and connector at once, as on the desktop.
    hooks: {
      onAuthMutation: () => {
        relay.accountChanged()
        runtime.getConnectorCloud()?.accountChanged()
      },
      onSignedIn: () => runtime.getConnectorCloud()?.signedIn(),
      onBeforeSignOut: () => {
        relay.signOutStarted()
        runtime.getConnectorCloud()?.signOutStarted()
      },
      onAfterSignOut: () => runtime.getConnectorCloud()?.signOutFinished()
    }
  })
  const server = new RoanServerSignIn({ account })
  installRoanServerSignIn(server)
  server.startDailyRefresh()
  registerCleanup(scheduleTeamPolicyRefresh(account))
  // A rotation saved only in memory would be replayed after restart and end the session family.
  getAppEnvironment().onWillQuit(flushUnsavedCloudSessions)
  registerCleanup(() => installRoanServerSignIn(null))
  // No browser here: Google sign-in prints its link and takes the pasted address, or a paired desktop's.
  installGoogleConnect(new GoogleConnect())
  registerCleanup(() => installGoogleConnect(null))
}
