// @vitest-environment happy-dom
import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { ComponentType } from 'react'
import type { TopLevelView } from '../../shared/ui-chrome/ui-chrome-types'
import { getDefaultSettings } from '../../shared/roan-profiles/constants'
import { RoanDesktopGate } from './components/roan/RoanDesktopGate'
import { useAppStore } from './store'
import Activity from './components/activity/ActivityPrototypePage'
import Artifacts from './components/artifacts/ArtifactsPage'
import Automations from './components/automations/AutomationsPage'
import Mobile from './components/mobile/MobilePage'
import Plugins from './components/plugins/PluginsPage'
import Settings from './components/settings/Settings'
import Skills from './components/skills/SkillsPage'
import Space from './components/workspace-space/WorkspaceSpacePage'
import Tasks from './components/task-page/TaskPage'
import Terminal from './components/terminal/workbench/Terminal'
import { RoanWorkbench } from './components/roan/RoanWorkbench'
import { roanUi, type RoanTab } from './components/roan/roan-ui-state'
import { applyRoanAuthStatus } from './components/roan/roan-auth-state'

const pages = {
  terminal: Terminal,
  settings: Settings,
  tasks: Tasks,
  activity: Activity,
  automations: Automations,
  space: Space,
  skills: Skills,
  plugins: Plugins,
  artifacts: Artifacts,
  mobile: Mobile
} satisfies Record<TopLevelView, ComponentType>

const initial = useAppStore.getState()
beforeEach(() => {
  const subscribe = () => () => {}
  const settings = getDefaultSettings('/fixture')
  // Keep desktop I/O in flight so the smoke test only exercises initial mounting.
  const pending = () => new Promise<never>(() => {})
  vi.stubGlobal('api', {
    ui: {},
    browser: {
      onDownloadRequested: subscribe,
      onDownloadFinished: subscribe,
      onGuestDiscardProtectionChanged: subscribe,
      onAudioStateChanged: subscribe
    },
    gh: { viewer: pending },
    runtime: { call: pending },
    runtimeEnvironments: { list: pending },
    settings: { get: pending },
    keybindings: { get: pending },
    plugins: { list: pending, onChanged: subscribe },
    preflight: { detectAgents: pending },
    speech: { getModelStates: pending, getCatalog: pending, onDownloadProgress: subscribe },
    updater: { getVersion: pending, getStatus: pending, onStatus: subscribe },
    roan: {
      onAuthChanged: subscribe,
      onWebAuthResult: subscribe,
      onWebAuthStarted: subscribe,
      consumeWebAuthResult: pending,
      getSettings: pending,
      getAuthStatus: pending,
      listWorkers: pending
    }
  })
  applyRoanAuthStatus(null)
  useAppStore.setState({ settings })
})

afterEach(() => {
  cleanup()
  roanUi.closePanel()
  roanUi.closeLogin()
  useAppStore.setState(initial, true)
  vi.unstubAllGlobals()
})

it.each(Object.entries(pages))('mounts the %s page in the desktop window', async (view, Page) => {
  useAppStore.setState({ activeView: view as TopLevelView })
  const { container } = render(
    <RoanDesktopGate>
      <Page />
    </RoanDesktopGate>
  )
  if (view === 'activity') {
    act(() => {
      window.dispatchEvent(new CustomEvent('roan:show-conversations'))
    })
    await act(() => vi.dynamicImportSettled())
    expect(await screen.findByRole('dialog', { name: 'Conversations' })).toBeTruthy()
  }
  expect(container.firstChild).toBeTruthy()
})

it.each(['tasks', 'workers', 'settings'] satisfies RoanTab[])(
  'mounts the %s workbench tab',
  (tab) => {
    roanUi.openPanel(tab)
    render(
      <RoanDesktopGate>
        <RoanWorkbench />
      </RoanDesktopGate>
    )
    expect(screen.getByTestId(`roan-tab-${tab}`).getAttribute('aria-current')).toBe('page')
  }
)
