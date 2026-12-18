import type {
  RoanCloudCapabilities,
  RoanCloudOrgSummary,
  RoanProfileCloudSummary
} from '../../../shared/roan-profiles/roan-profiles'

export type RoanCloudSessionExchangeResponse = {
  accessToken: string
  refreshToken: string
  expiresAt: number
  cloud: RoanProfileCloudSummary
  organizations?: RoanCloudOrgSummary[]
  capabilities: RoanCloudCapabilities
  /** From a refresh that sent this install's machine id, on an auth service that issues it. */
  wakeToken?: RoanCloudWakeToken
}

/** Opens the invite wake socket only; refused as any other token. */
export type RoanCloudWakeToken = { token: string; expiresAt: number }
