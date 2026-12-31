import { serviceSite } from '../../roan/roan-service-site'
import { isPluginInstallLinkArgument } from '../../../shared/plugins/catalog/plugin-install-link'
import { parseSkillShareId } from '../../../shared/skills/sharing/skill-share-link'

/** macOS open-url: claim only links ROAN IDE routes, so other schemes keep their default handling. */
export function isRoutedRoanDeepLink(url: string): boolean {
  return parseSkillShareId(url, serviceSite().baseUrl) !== null || isPluginInstallLinkArgument(url)
}
