/** Google issues a refresh token only for an offline request with consent. */
export function withProviderOfflineAccess(url: URL): URL {
  if (url.origin !== 'https://accounts.google.com' || url.searchParams.has('access_type')) {
    return url
  }
  const next = new URL(url)
  next.searchParams.set('access_type', 'offline')
  if (!next.searchParams.has('prompt')) {
    next.searchParams.set('prompt', 'consent')
  }
  return next
}
