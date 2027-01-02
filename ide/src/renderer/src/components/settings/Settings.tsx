import { useEffect, useRef } from 'react'
import { useSettingsStoreModel } from './page/use-settings-store-model'
import { useSettingsInteractionController } from './page/use-settings-interaction-controller'
import { useSettingsPageEffects } from './page/use-settings-page-effects'
import { useSettingsNavigationModel } from './navigation/use-settings-navigation-model'
import { isHostsSubPageUnavailable } from './page/settings-project-subpage-availability'
import { useSettingsTerminalModel } from './page/use-settings-terminal-model'
import { useSettingsRepoScrollEffects } from './navigation/use-settings-repo-scroll-effects'
import { buildSettingsViewModel, useSettingsNavigationActions } from './page/settings-view-model'
import { renderSettingsLoading, renderSettingsPage } from './page/settings-page-renderer'
import type {
  LoadedSettingsStoreModel,
  SettingsRenderContext
} from './page/settings-render-context'
import { useTranslate } from '../../i18n/use-translate'

function Settings(): React.JSX.Element {
  const t = useTranslate()
  const model = useSettingsStoreModel()
  const interactions = useSettingsInteractionController(model)
  useSettingsPageEffects(model, interactions)
  const navigation = useSettingsNavigationModel(model, interactions)
  const restored = useRef(false)
  const {
    settings,
    settingsNavigationTarget,
    settingsSearchQuery,
    activeSectionId,
    setActiveSectionId
  } = model
  useEffect(() => {
    if (!settings) {
      return
    }
    const key = 'roan.lastSettingsPage'
    try {
      if (!restored.current) {
        restored.current = true
        const previous = localStorage.getItem(key)
        if (
          !settingsNavigationTarget &&
          !settingsSearchQuery &&
          previous &&
          navigation.navSections.some((item) => item.id === previous)
        ) {
          setActiveSectionId(previous)
          return
        }
      }
      if (
        !settingsSearchQuery &&
        !settingsNavigationTarget &&
        navigation.navSections.some((item) => item.id === activeSectionId)
      ) {
        localStorage.setItem(key, activeSectionId)
      }
    } catch {
      /* Storage can be disabled. */
    }
  }, [
    settings,
    settingsNavigationTarget,
    settingsSearchQuery,
    activeSectionId,
    setActiveSectionId,
    navigation.navSections
  ])
  const terminal = useSettingsTerminalModel(model, navigation)
  useSettingsRepoScrollEffects(model, interactions, navigation, terminal)
  const actions = useSettingsNavigationActions(model, interactions)

  if (!model.settings) {
    return renderSettingsLoading(interactions, t)
  }

  const view = buildSettingsViewModel(model, navigation, t)
  if (
    isHostsSubPageUnavailable({
      projectSubPage: model.projectSubPage,
      activeSectionId: model.activeSectionId,
      pendingSectionId: interactions.pendingNavSectionRef.current,
      activeProject: view.activeProject,
      activeCheckout: view.activeCheckout,
      repos: model.repos
    })
  ) {
    model.setProjectSubPage(null)
  }
  const context: SettingsRenderContext = {
    model: model as LoadedSettingsStoreModel,
    interactions,
    navigation,
    terminal,
    actions,
    view
  }
  return renderSettingsPage(context, t)
}

export default Settings
