import { ROAN_CLOUD_TEAM_POLICY_FLAGS } from '../../shared/roan-profiles/roan-cloud-team-policy'
import { getActiveTeamCapabilities } from '../roan-profiles/cloud-auth/active-team-capabilities'
import { RuntimeClientError } from './runtime-client-error'

export function assertTeamAllowsComputerUse(): void {
  if (getActiveTeamCapabilities()?.flags[ROAN_CLOUD_TEAM_POLICY_FLAGS.computerUse] === false) {
    throw new RuntimeClientError(
      'computer_use_disabled',
      'Computer Use is turned off by your team.'
    )
  }
}
