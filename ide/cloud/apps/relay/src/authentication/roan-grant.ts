// Call only after ES256 verification. The issuer also checks the exact issued JWT and its parent key.
export async function isActiveRoanGrant(
  issuer: string,
  token: string,
  header: { kid?: string },
  claims: { iat?: number; exp?: number; aud?: string | string[]; jti?: string }
): Promise<boolean> {
  const { iat, exp } = claims
  const now = Date.now() / 1000
  if (
    typeof header.kid !== 'string' || !header.kid ||
    typeof claims.jti !== 'string' || !claims.jti ||
    claims.aud !== 'roan-relay' ||
    typeof iat !== 'number' || !Number.isSafeInteger(iat) || iat > now + 5 ||
    typeof exp !== 'number' || !Number.isSafeInteger(exp) || exp <= now ||
    exp <= iat || exp - iat > 180 || token.length > 8192
  ) return false

  try {
    const response = await fetch(`${issuer}/v1/relay/introspect`, {
      method: 'POST',
      headers: { authorization: `Bearer ${token}` },
      cache: 'no-store',
      redirect: 'error',
      signal: AbortSignal.timeout(2_000)
    })
    if (response.status !== 200) {
      await response.body?.cancel()
      return false
    }
    const result = (await response.json()) as { active?: boolean; jti?: string }
    return result.active === true && result.jti === claims.jti && Date.now() < exp * 1000
  } catch {
    return false
  }
}
