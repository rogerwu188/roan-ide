// Whether bots are on: the user's setting, unless their ROAN IDE Cloud team blocks them. Kept apart from the bot
// catalog so workspace activation and the app rail can read it without importing the catalog (which imports them).
import type { AppState } from '@/store/types'
import {
  isRoanCloudTeamFeatureBlocked,
  ROAN_CLOUD_TEAM_POLICY_FLAGS
} from '../../../shared/roan-profiles/roan-cloud-team-policy'

export function selectBotsEnabled(
  state: Pick<AppState, 'settings' | 'roanProfileAuthStatus'>
): boolean {
  return (
    state.settings?.botsEnabled !== false &&
    !isRoanCloudTeamFeatureBlocked(state.roanProfileAuthStatus, ROAN_CLOUD_TEAM_POLICY_FLAGS.bots)
  )
}
