import { createLocalizedCatalog } from '@/i18n/localized-catalog'
import { translate } from '@/i18n/i18n'
import { translateSearchKeyword } from '../../search/settings-search-keywords'

export const getRoanAccountSettingsSearchEntries = createLocalizedCatalog(() => [
  {
    title: translate('auto.components.settings.roanAccount.account', 'ROAN IDE account'),
    description: translate(
      'auto.components.settings.roanAccount.searchDescription',
      'Sign in or out of the account used by Artifacts and ROAN IDE Relay.'
    ),
    keywords: [
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordAccount', 'account'),
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordLogin', 'login'),
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordLogout', 'logout'),
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordSignIn', 'sign in'),
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordSignOut', 'sign out'),
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordRelay', 'relay'),
      ...translateSearchKeyword('auto.components.settings.roanAccount.keywordCloud', 'cloud')
    ]
  }
])
