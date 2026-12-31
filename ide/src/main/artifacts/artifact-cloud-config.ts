import { getAppEnvironment, hasAppEnvironment } from '../../shared/app-lifecycle/app-environment'
import { serviceSite } from '../roan/roan-service-site'
import { schedulerOrigin } from '../../shared/roan/scheduler-url'
import { trustedSharingSite } from '../../shared/skills/sharing/skill-share-link'

// Plain Node hosts have no desktop credentials. A desktop reads its current server per operation.
let readSite = () => serviceSite().baseUrl

export function setSharingSiteReader(reader: () => string): void {
  readSite = reader
}

export function resolveArtifactCloudApiUrl(override?: string): string {
  const active = schedulerOrigin(readSite())
  const origin = active && trustedSharingSite(override || active, active)
  if (
    !origin ||
    (origin.startsWith('http:') && hasAppEnvironment() && getAppEnvironment().isPackaged())
  ) {
    throw new Error('Untrusted ROAN OS sharing origin')
  }
  return origin
}

export function skillPackageDownloadOrigins(): string[] {
  return [resolveArtifactCloudApiUrl()]
}

export function assertSharingUrl(value: string, origin: string): void {
  const url = new URL(value)
  if (
    url.username ||
    url.password ||
    url.origin !== origin ||
    !['http:', 'https:'].includes(url.protocol)
  ) {
    throw new Error('Untrusted sharing URL')
  }
}

export function allowsArtifactCloudAuthOverride(
  env: NodeJS.ProcessEnv = process.env,
  packaged = hasAppEnvironment() && getAppEnvironment().isPackaged()
): boolean {
  return env.NODE_ENV !== 'production' && !packaged
}
