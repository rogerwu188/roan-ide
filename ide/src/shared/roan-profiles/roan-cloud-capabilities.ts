import type { RoanCloudTeamPolicy } from './roan-cloud-team-policy'

export type RoanCloudCapabilityFlags = Record<string, boolean>

export type RoanCloudCapabilities = {
  flags: RoanCloudCapabilityFlags
  refreshedAt: number
  refreshedAtSource?: 'server' | 'fallback'
  receivedAt?: number
  teamPolicy?: RoanCloudTeamPolicy
  /** The web console's https origin, as auth advertises it (its ticket URLs land there). */
  consoleOrigin?: string
}

/**
 * The Relay one-link rollout, resolved per account by ROAN IDE Cloud (permille plus an account
 * allowlist on the server); absent means off.
 */
export const ROAN_CLOUD_RELAY_ONE_LINK_FLAG = 'relay.oneLink'

/** Sharing agents with teammates, resolved per account by ROAN IDE Cloud; absent means off. */
export const ROAN_CLOUD_TEAM_SHARING_FLAG = 'bots.teamSharing'

/** Feishu/Lark connector off switch: on when absent, off for an account ROAN IDE Cloud sends false to. */
export const ROAN_CLOUD_LARK_CONNECTOR_FLAG = 'bots.larkConnector'

/** Telegram connector off switch: on when absent, off for an account ROAN IDE Cloud sends false to. */
export const ROAN_CLOUD_TELEGRAM_CONNECTOR_FLAG = 'bots.telegramConnector'
