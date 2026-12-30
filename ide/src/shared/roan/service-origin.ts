// Optional web services are independent of the scheduler. Never forward data to another deployment.
export function serviceOrigin(): string {
  const value = typeof process === 'undefined' ? '' : process.env?.ROAN_SERVICE_ORIGIN?.trim()
  if (!value) return ''
  try {
    const url = new URL(value)
    if (url.protocol === 'https:' && !url.username && !url.password &&
        url.pathname === '/' && !url.search && !url.hash) return url.origin
  } catch {
    // Invalid values disable the integration.
  }
  return ''
}

export function serviceUrl(path: string): string {
  const origin = serviceOrigin()
  return origin ? origin + path : ''
}
