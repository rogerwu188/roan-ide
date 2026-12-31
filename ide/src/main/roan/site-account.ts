import { serviceSite, siteCredential } from './roan-service-site'

export type SiteAccount = {
  baseUrl: string
  key: string
  current: () => boolean
}

// The background service shares these callers, so the desktop keychain is only reached through its provider.
export async function siteAccount(): Promise<SiteAccount | null> {
  const { baseUrl } = serviceSite()
  try {
    const login = await siteCredential(baseUrl)
    if (!login) {
      return null
    }
    const current = () => {
      try {
        login.assertCurrent()
        return true
      } catch {
        return false
      }
    }
    return { baseUrl, key: login.key, current }
  } catch {
    return null
  }
}

export function siteUrl(baseUrl: string, path: string): URL {
  const url = new URL(path, baseUrl)
  if (url.origin !== baseUrl || url.username || url.password) throw new Error('Invalid site URL')
  return url
}
