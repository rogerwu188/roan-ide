// The ROAN IDE web console, where team and admin settings are managed. The desktop only links to it;
// main opens the page in the system browser through a single-use ticket URL from auth.
import type { RoanProfileAuthStatus } from './roan-profiles/roan-profiles'

/** The capability auth sets for accounts that can use the web console. */
export const ROAN_CLOUD_CONSOLE_CAPABILITY = 'billing'

const ROAN_CLOUD_CONSOLE_SECTIONS = ['home'] as const
export type RoanCloudConsoleSection = (typeof ROAN_CLOUD_CONSOLE_SECTIONS)[number]

export type RoanCloudConsoleOpenArgs = { section: RoanCloudConsoleSection }

export type RoanCloudConsoleOpenResult =
  /** `ticketError`: a signed-in desktop's ticket failed or pointed off the allowed origins. */
  | { status: 'opened'; signedIn: boolean; ticketError?: 'failed' | 'rejected' }
  | { status: 'unconfigured' }
  | { status: 'failed'; error: string }

export function isRoanCloudConsoleSection(value: unknown): value is RoanCloudConsoleSection {
  return ROAN_CLOUD_CONSOLE_SECTIONS.some((section) => section === value)
}

/** UI only: the console re-checks access server side. */
export function isRoanCloudConsoleAvailable(auth: RoanProfileAuthStatus | null): boolean {
  return (
    auth?.state === 'connected' && auth.capabilities?.flags[ROAN_CLOUD_CONSOLE_CAPABILITY] === true
  )
}
