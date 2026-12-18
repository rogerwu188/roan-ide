import { DeveloperPermissionsPane } from '../developer-permissions/DeveloperPermissionsPane'
import { PrivacyPane } from '../privacy/PrivacyPane'
import { RuntimeEnvironmentsPane } from '../runtime-environments/catalog/RuntimeEnvironmentsPane'
import { RuntimeServersPageProvider } from '../runtime-environments/runtime-servers-page-context'
import { RoanWorkersPanel } from '@/components/roan/RoanWorkersPanel'
import { SettingsSection } from '../section-layout/SettingsSection'
import { translate } from '@/i18n/i18n'
import type { Translate } from '@/i18n/use-translate'
import type { SettingsRenderContext } from './settings-render-context'

export function renderServersSettingsSection(
  context: SettingsRenderContext,
  t: Translate = translate
): React.JSX.Element {
  const { model, navigation, view } = context
  const mounted = view.isSectionMounted('servers')
  return (
    <RuntimeServersPageProvider>
      <SettingsSection
        id="servers"
        title={t('auto.components.settings.Settings.022effa46f', 'Remote ROAN IDE servers')}
        description={
          model.isWebClient
            ? t('auto.components.settings.Settings.7686cb5c36', 'Connect to a saved ROAN IDE server.')
            : t(
                'auto.components.settings.Settings.remoteServersDescription',
                'Work on another machine from here.'
              )
        }
        searchEntries={navigation.getSectionSearchEntries('servers')}
        fullWidthDescriptionOnNarrow
      >
        {mounted ? (
          <RuntimeEnvironmentsPane
            settings={model.settings}
            setActiveRuntimeEnvironmentPreference={model.setActiveRuntimeEnvironmentPreference}
            canGeneratePairingUrl={!model.isWebClient}
            allowLocalRuntime={!model.isWebClient}
            addServerIntentSignal={model.remoteServerAddIntentSignal}
          />
        ) : null}
      </SettingsSection>
    </RuntimeServersPageProvider>
  )
}

export function renderSshSettingsSection(
  context: SettingsRenderContext,
  t: Translate = translate
): React.JSX.Element | null {
  const { model, navigation, view } = context
  const mounted = view.isSectionMounted('ssh')
  return model.showDesktopOnlySettings ? (
    <SettingsSection
      id="ssh"
      title={t('auto.components.settings.Settings.045db77e21', '算力池')}
      description={t(
        'auto.components.settings.Settings.c2ee313198',
        '只读查看 ROAN 算力池中的机器与槽位（/v1/workers）。'
      )}
      searchEntries={navigation.getSectionSearchEntries('ssh')}
    >
      {mounted ? (
        <div className="flex min-h-[50vh] flex-col">
          <RoanWorkersPanel compact />
        </div>
      ) : null}
    </SettingsSection>
  ) : null
}

export function renderDeveloperPermissionsSettingsSection(
  context: SettingsRenderContext,
  t: Translate = translate
): React.JSX.Element | null {
  const { model, navigation, view } = context
  return model.showDesktopOnlySettings && model.isMac ? (
    <SettingsSection
      id="developer-permissions"
      title={t('auto.components.settings.Settings.65660d4548', 'macOS Permissions')}
      description={t(
        'auto.components.settings.Settings.9b83cc62c2',
        'macOS privacy access for terminal-launched developer tools.'
      )}
      searchEntries={navigation.getSectionSearchEntries('developer-permissions')}
    >
      {view.isSectionMounted('developer-permissions') ? <DeveloperPermissionsPane /> : null}
    </SettingsSection>
  ) : null
}

export function renderPrivacySettingsSection(
  context: SettingsRenderContext,
  t: Translate = translate
): React.JSX.Element {
  const { model, navigation, view } = context
  return (
    <SettingsSection
      id="privacy"
      title={t('auto.components.settings.Settings.742ca66ea6', 'Privacy & telemetry')}
      description={t(
        'auto.components.settings.Settings.c1b43dc4e2',
        'Anonymous usage data and telemetry controls.'
      )}
      searchEntries={navigation.getSectionSearchEntries('privacy')}
    >
      {view.isSectionMounted('privacy') ? <PrivacyPane settings={model.settings} /> : null}
    </SettingsSection>
  )
}
