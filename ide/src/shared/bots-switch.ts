// Settings › Bots › Enable bots: on unless turned off, so a profile saved before the setting has bots.
import type { GlobalSettings } from './settings/global-settings-types'

export const BOTS_DISABLED_CODE = 'bots_disabled'

export const BOTS_DISABLED_MESSAGE =
  'Bots are turned off in Settings › Bots. Turn on Enable bots there to create or use a bot.'

export class BotsDisabledError extends Error {
  readonly code = BOTS_DISABLED_CODE

  constructor(message = BOTS_DISABLED_MESSAGE) {
    super(message)
    this.name = 'BotsDisabledError'
  }
}

export function isBotsEnabled(
  settings: Pick<GlobalSettings, 'botsEnabled'> | null | undefined
): boolean {
  return settings?.botsEnabled !== false
}

/** Turns bots on once for profiles saved while the default was off: that false can't be told from a choice. */
export function normalizeBotsEnabledDefaultOn(
  settings: Pick<GlobalSettings, 'botsEnabled' | 'botsEnabledDefaultedOn'> | undefined
): { botsEnabled: boolean; botsEnabledDefaultedOn: true } {
  return {
    botsEnabled: settings?.botsEnabledDefaultedOn === true ? isBotsEnabled(settings) : true,
    botsEnabledDefaultedOn: true
  }
}
