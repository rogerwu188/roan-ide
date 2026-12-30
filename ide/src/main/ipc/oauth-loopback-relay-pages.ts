import type { OauthLoopbackOutcome } from '../../shared/oauth-loopback-ipc'
import { translateMain } from '../i18n/main-translate'
import { roanCallbackOutcome } from '../roan-profiles/cloud-auth/profile-cloud-callback-page'

export const oauthLoopbackOutcomeHtml = ({ ok, heading, line }: OauthLoopbackOutcome): string =>
  roanCallbackOutcome({
    ok,
    heading:
      heading ??
      (ok
        ? translateMain('bots.toolApp.signedIn', 'Signed in')
        : translateMain('auth.callback.couldNotSignIn', 'Couldn’t sign in')),
    line:
      line ??
      (ok
        ? translateMain(
            'auth.callback.closeTabReturnRoan',
            'You can close this tab and return to ROAN IDE.'
          )
        : translateMain('auth.callback.returnAndTryAgain', 'Return to ROAN IDE and try again.'))
  })

export const oauthLoopbackHoldPendingHtml = (): string =>
  roanCallbackOutcome({
    ok: null,
    heading: translateMain('auth.callback.finishingInRoan', 'Finishing in ROAN IDE'),
    line: translateMain(
      'auth.callback.checkInRoan',
      'Return to ROAN IDE to check whether sign-in completed.'
    )
  })

export const oauthLoopbackStrayMessage = (): string =>
  translateMain('auth.callback.nothingToFinish', 'Nothing to finish here. Return to ROAN IDE.')
