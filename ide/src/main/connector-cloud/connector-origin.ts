import { cleanCloudServiceOrigin } from '../../shared/network/cloud-service-url'

import { serviceSite } from '../roan/roan-service-site'

export function resolveConnectorOrigin(env: NodeJS.ProcessEnv, packaged: boolean): string {
  const site = serviceSite()
  return site.activeOwner
    ? site.baseUrl
    : (cleanCloudServiceOrigin(env.ROAN_CONNECTOR_URL, !packaged) ?? site.baseUrl)
}
