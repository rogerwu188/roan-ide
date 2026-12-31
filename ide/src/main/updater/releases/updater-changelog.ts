import type { ChangelogData } from '../../../shared/updater/update-status-types'
import { mainI18n } from '../../i18n/main-translate'

export async function fetchChangelog(
  incomingVersion: string,
  localVersion: string
): Promise<ChangelogData | null> {
  try {
    // Loaded on demand so the updater chunk stays independent of plugin code.
    const { readSiteDocument } = await import('../../roan/site-document')
    const { json, baseUrl } = await readSiteDocument(
      '/v1/whats-new/changelog.json',
      2 * 1024 * 1024
    )
    if (!Array.isArray(json)) return null
    const index = json.findIndex((e) => e?.version === incomingVersion)
    const local = json.findIndex((e) => e?.version === localVersion)
    const entry = json[index]
    if (!entry) return null
    const localized = entry[mainI18n.language]
    const { title, description } = localized?.title && localized?.description ? localized : entry
    if (typeof title !== 'string' || typeof description !== 'string') return null
    // The site serves a single changelog page. Never trust a feed to choose an external link.
    const releaseNotesUrl = new URL(
      '/v1/changelog#v' + encodeURIComponent(incomingVersion),
      baseUrl
    ).href
    return {
      release: { title, description, releaseNotesUrl },
      releasesBehind: local > index ? local - index : null
    }
  } catch {
    return null
  }
}
