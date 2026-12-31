import { createLocalizedCatalog } from '@/i18n/localized-catalog'
import { translate } from '@/i18n/i18n'

export const getRoanAccountSettingsSearchEntries = createLocalizedCatalog(() => [
  {
    title: translate('auto.components.settings.roanAccount.account', 'ROAN IDE account'),
    description: translate(
      'sitePages.description',
      'Manage your account, organization, members and usage on ROAN OS.'
    ),
    keywords: [
      translate('sitePages.account', 'Account and devices'),
      translate('sitePages.org', 'Organization settings'),
      translate('sitePages.members', 'Members and permissions'),
      translate('sitePages.home', 'Console'),
      translate('sitePages.usage', 'Usage'),
      translate('sitePages.projects', 'Manage projects')
    ]
  }
])
