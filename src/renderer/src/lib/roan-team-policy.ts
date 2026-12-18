import { useAppStoreKey } from '@/store/use-app-store-keys'
import {
  isRoanCloudTeamFeatureBlocked,
  type RoanCloudTeamFeatureFlag
} from '../../../shared/roan-profiles/roan-cloud-team-policy'

export function useRoanTeamFeatureBlocked(flag: RoanCloudTeamFeatureFlag): boolean {
  return useAppStoreKey('roanProfileAuthStatus', (roanProfileAuthStatus) =>
    isRoanCloudTeamFeatureBlocked(roanProfileAuthStatus, flag)
  )
}
