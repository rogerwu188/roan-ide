import { afterEach, expect, it } from 'vitest'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { createUIStore } from './ui-slice-test-harness'

afterEach(() => roanUi.resetAccount())

it('dismisses the workbench and its diff before opening or reselecting a page', () => {
  const store = createUIStore()
  const pages = {
    tasks: () => store.getState().openTaskPage(),
    automations: store.getState().openAutomationsPage,
    artifacts: store.getState().openArtifactsPage,
    skills: store.getState().openSkillsPage,
    plugins: store.getState().openPluginsPage,
    settings: store.getState().openSettingsPage,
    mobile: store.getState().openMobilePage,
    terminal: () => store.getState().setActiveView('terminal')
  }
  store.subscribe((state, previous) => {
    if (state.activeView !== previous.activeView) {
      expect(getRoanUiState().panelOpen).toBe(false)
    }
  })
  for (const [page, open] of Object.entries(pages)) {
    roanUi.openPanel('workers')
    roanUi.openDiff({ taskId: 't1', ref: 'main', label: 'changes' })
    open()
    expect(store.getState().activeView).toBe(page)
    expect(getRoanUiState()).toMatchObject({ panelOpen: false, diff: null })
    roanUi.openPanel()
    open()
    expect(getRoanUiState().panelOpen).toBe(false)
  }
})
