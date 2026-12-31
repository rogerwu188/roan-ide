export const ROAN_DEFAULT_SCHEDULER_URL = 'http://127.0.0.1:8787'

// Both the desktop client and the standalone CLI send bearer credentials here.
export function schedulerOrigin(raw: string): string | null {
  try {
    const value = raw.trim()
    if (!/^https?:\/\/[^/\\?#@\s]+\/*$/i.test(value)) {
      return null
    }
    const url = new URL(value)
    const local = ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)
    if (
      url.username ||
      url.password ||
      url.search ||
      url.hash ||
      url.pathname !== '/' ||
      (url.protocol !== 'https:' && !(local && url.protocol === 'http:'))
    ) {
      return null
    }
    return url.origin
  } catch {
    return null
  }
}
