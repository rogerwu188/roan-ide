import { readFetchResponseBytesWithinLimit } from '../../../shared/network/fetch-response-body'
import { getMainHttpClient } from '../../network/http-client'
import { serviceSite } from '../../roan/roan-service-site'
import { BotToolSignInError } from './bot-tool-oauth'

// Only public metadata from the selected site, with no account credentials or redirects.
export async function siteClientDocument(signal?: AbortSignal) {
  const url = new URL('/docs/oauth/client-metadata.json', serviceSite().baseUrl)
  if (url.protocol !== 'https:' || url.username || url.password) {
    throw new BotToolSignInError('unsupported')
  }
  const deadline = AbortSignal.timeout(5000)
  try {
    const response = await getMainHttpClient().fetch(url.href, {
      credentials: 'omit',
      redirect: 'manual',
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, deadline]) : deadline
    })
    if (response.status !== 200) {
      await response.body?.cancel()
      throw new BotToolSignInError('unsupported')
    }
    const bytes = await readFetchResponseBytesWithinLimit(response, 64 * 1024)
    const data: unknown = JSON.parse(new TextDecoder().decode(bytes))
    if (
      data &&
      typeof data === 'object' &&
      'client_id' in data &&
      data.client_id === url.href &&
      'redirect_uris' in data &&
      Array.isArray(data.redirect_uris) &&
      data.redirect_uris.includes('http://127.0.0.1/callback') &&
      'token_endpoint_auth_method' in data &&
      data.token_endpoint_auth_method === 'none'
    ) {
      return { client_id: url.href }
    }
  } catch {
    signal?.throwIfAborted()
  }
  throw new BotToolSignInError('unsupported')
}
