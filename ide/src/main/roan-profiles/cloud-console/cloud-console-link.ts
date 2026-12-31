import type {
  RoanCloudConsoleOpenResult,
  RoanCloudConsoleSection
} from '../../../shared/roan-cloud-console'
import { schedulerOrigin } from '../../../shared/roan/scheduler-url'

export function consoleLink(site: string, section: RoanCloudConsoleSection): string | null {
  const origin = schedulerOrigin(site)
  if (!origin || section !== 'home') return null
  return origin + '/admin'
}

export async function openRoanCloudConsole(
  _userDataPath: string,
  section: RoanCloudConsoleSection,
  openBrowser: (url: string) => Promise<void>
): Promise<RoanCloudConsoleOpenResult> {
  const { siteAccount } = await import('../../roan/site-account')
  const account = await siteAccount()
  const url = account && consoleLink(account.baseUrl, section)
  if (!url) return { status: 'unconfigured' }
  try {
    await openBrowser(url)
    return { status: 'opened', signedIn: false }
  } catch {
    return { status: 'failed', error: 'browser_unavailable' }
  }
}
