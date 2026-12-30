/**
 * Single trusted source deciding whether ROAN IDE Mobile may offer a download for a phone platform.
 *
 * Verified facts for ROAN IDE 0.1.4:
 * - The iOS App Store listing id6766130217 is a third-party app (Orca IDE), confirmed by Apple; it is
 *   not ROAN IDE Mobile.
 * - The desktop downloads page (`/v1/ide/downloads`) ships macOS and Windows installers only; it has
 *   no Android APK and is not an install guide for a phone app.
 * - No ROAN-owned iOS or Android distribution has been verified.
 *
 * Every install entry reads availability through this module:
 * - the Mobile page download step (hero flow), including its install QR code and copied link;
 * - Settings → Mobile.
 * Register a platform's release in ROAN_VERIFIED_MOBILE_RELEASES only after the ROAN release process
 * verifies that the store listing or APK belongs to ROAN; all entries then recover from that change.
 */

export type RoanMobilePlatform = 'ios' | 'android'

export const ROAN_MOBILE_PLATFORMS: readonly RoanMobilePlatform[] = Object.freeze(['ios', 'android'])

export type RoanMobileReleaseKind = 'app-store' | 'play-store' | 'direct-apk'

/** A release record issued by the ROAN release verification process. */
export type VerifiedRoanMobileRelease = {
  readonly platform: RoanMobilePlatform
  readonly kind: RoanMobileReleaseKind
  readonly url: string
  readonly publisher: 'ROAN'
  readonly verifiedAt: string
}

export type RoanMobileAppAvailability =
  | {
      readonly available: true
      readonly platform: RoanMobilePlatform
      readonly kind: RoanMobileReleaseKind
      readonly url: string
      readonly sourceId: string
    }
  | {
      readonly available: false
      readonly platform: RoanMobilePlatform
      readonly reason: 'no-verified-release'
      readonly sourceId: string
    }

export const ROAN_MOBILE_DISTRIBUTION_SOURCE_ID = 'roan-mobile-app-distribution.v1'

/**
 * The only list allowed to make a mobile download entry available.
 * Intentionally empty: no ROAN-owned iOS or Android distribution is verified for 0.1.4.
 */
export const ROAN_VERIFIED_MOBILE_RELEASES: readonly VerifiedRoanMobileRelease[] = Object.freeze([])

// Apple confirmed this App Store id is Orca IDE, a third party. Never offer it as ROAN IDE Mobile.
const KNOWN_THIRD_PARTY_APP_STORE_IDS: ReadonlySet<string> = new Set(['6766130217'])
// Desktop installer downloads (macOS/Windows only). It is not an Android APK or an install guide.
const DESKTOP_DOWNLOADS_PATH = /\/v1\/ide\/downloads\/?$/i
const APP_STORE_APP_PATH = /^\/(?:[a-z]{2}\/)?app\/[a-z0-9-]+\/id(\d+)\/?$/i
const PLAY_STORE_DETAILS_PATH = /^\/store\/apps\/details\/?$/i
const DIRECT_APK_PATH = /\.apk$/i

function parseHttpsUrl(raw: string): URL | null {
  let url: URL
  try {
    url = new URL(raw)
  } catch {
    return null
  }
  if (url.protocol !== 'https:') {
    return null
  }
  if (url.username !== '' || url.password !== '') {
    return null
  }
  return url
}

/** Whether one record can be trusted as a ROAN IDE Mobile download for its platform. */
export function isTrustedRoanMobileRelease(release: VerifiedRoanMobileRelease): boolean {
  if (release.publisher !== 'ROAN' || release.verifiedAt.trim() === '') {
    return false
  }
  const url = parseHttpsUrl(release.url)
  if (!url || DESKTOP_DOWNLOADS_PATH.test(url.pathname)) {
    return false
  }
  if (release.platform === 'ios') {
    if (release.kind !== 'app-store' || url.hostname.toLowerCase() !== 'apps.apple.com') {
      return false
    }
    const match = APP_STORE_APP_PATH.exec(url.pathname)
    return match !== null && !KNOWN_THIRD_PARTY_APP_STORE_IDS.has(match[1])
  }
  if (release.kind === 'direct-apk') {
    const hostname = url.hostname.toLowerCase()
    const roanHost = hostname === 'roan.example.com' || hostname.endsWith('.roan.example.com')
    return roanHost && DIRECT_APK_PATH.test(url.pathname)
  }
  if (release.kind === 'play-store') {
    return (
      url.hostname.toLowerCase() === 'play.google.com' &&
      PLAY_STORE_DETAILS_PATH.test(url.pathname) &&
      (url.searchParams.get('id') ?? '').trim() !== ''
    )
  }
  return false
}

/**
 * Resolve availability from the trusted release list.
 * `releases` is injectable so offline tests can cover the recovery path without editing the source.
 */
export function resolveRoanMobileAppAvailability(
  platform: RoanMobilePlatform,
  releases: readonly VerifiedRoanMobileRelease[] = ROAN_VERIFIED_MOBILE_RELEASES
): RoanMobileAppAvailability {
  for (const release of releases) {
    if (release.platform !== platform || !isTrustedRoanMobileRelease(release)) {
      continue
    }
    return {
      available: true,
      platform,
      kind: release.kind,
      url: release.url,
      sourceId: ROAN_MOBILE_DISTRIBUTION_SOURCE_ID
    }
  }
  return {
    available: false,
    platform,
    reason: 'no-verified-release',
    sourceId: ROAN_MOBILE_DISTRIBUTION_SOURCE_ID
  }
}
