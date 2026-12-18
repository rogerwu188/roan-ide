import { ROAN_CLOUD_TEAM_POLICY_FLAGS } from '../../shared/roan-profiles/roan-cloud-team-policy'
import { isTeamFeatureBlocked } from '../roan-profiles/cloud-auth/active-team-capabilities'

export function isKeepAwakeBlockedByTeam(): boolean {
  return isTeamFeatureBlocked(ROAN_CLOUD_TEAM_POLICY_FLAGS.keepAwake)
}
