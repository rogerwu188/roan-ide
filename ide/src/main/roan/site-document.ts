import { mainI18n } from '../i18n/main-translate'
import { fetchBoundedJson } from '../plugins/catalog/plugin-bounded-json-fetch'

type DocumentPath =
  | '/v1/plugins/catalog.json'
  | '/v1/plugins/stats.json'
  | '/v1/plugins/kill-list.json'
  | '/v1/whats-new/changelog.json'

// These documents are public. A login selects their host but its credential stays local.
export async function readSiteDocument(
  path: DocumentPath,
  maxBytes: number,
  fetcher: typeof fetch = fetch
) {
  const { siteAccount, siteUrl } = await import('./site-account')
  const account = await siteAccount()
  if (!account) throw new Error('Site unavailable')
  const { baseUrl } = account
  const json = await fetchBoundedJson(fetcher, siteUrl(baseUrl, path).href, {
    label: path,
    maxBytes,
    timeoutMs: 5000,
    language: mainI18n.language
  })
  if (!account.current()) throw new Error('Site changed')
  return { json, baseUrl }
}
