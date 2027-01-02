import {
  installQuotaPreview,
  clearQuotaPreview,
  checkPreviewDetails
} from '../roan/fixtures/member-quota-preview'
import { setRendererUiLanguage } from '@/i18n/i18n'
// The rail's account button and its one flat menu: signed in/out, setup unfinished, and a long account name.
import React from 'react'
import { defineFixture } from '../../component-fixtures/component-fixture'
import { useHelpMenuController, type SetupMilestones } from '../sidebar/chrome/help-menu-controller'
import type { RoanProfileAuthStatus } from '../../../../shared/roan-profiles/roan-profiles'
import { AppRailAccountMenu } from './AppRailAccountMenu'
import { AppRail } from './AppRail'
import { useAppStore } from '@/store'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { ConfirmationDialogProvider } from '../dismiss/confirmation/confirmation-dialog'

const SIGNED_OUT: RoanProfileAuthStatus = {
  activeProfileId: 'fixture',
  configured: true,
  state: 'local',
  persistence: 'encrypted'
}
const cloudAccount = (displayName: string, email: string): RoanProfileAuthStatus => ({
  ...SIGNED_OUT,
  state: 'connected',
  cloud: { cloudProfileId: 'c1', userId: 'u1', email, displayName, linkedAt: 1 }
})
const ALEX = cloudAccount('Alex Chen', 'alex@example.com')
const LONG = cloudAccount(
  'Alexandra Montgomery-Whitfield',
  'alexandra.montgomery-whitfield@example.com'
)
const SETUP: SetupMilestones = { done: 3, total: 5 }

function RailShell({
  milestones = null,
  height = 600,
  settingsActive = false
}: {
  milestones?: SetupMilestones | null
  height?: number
  settingsActive?: boolean
}): React.JSX.Element {
  const help = useHelpMenuController(null, 'grouped')
  return (
    <div className="flex" style={{ height }}>
      <div className="flex w-10 shrink-0 flex-col items-center justify-end border-r border-worktree-sidebar-border bg-worktree-sidebar pb-1">
        <AppRailAccountMenu
          help={help}
          milestones={milestones}
          settingsActive={settingsActive}
          onOpenSettings={() => {}}
          tabStop
        />
      </div>
      <div className="flex-1 bg-background" />
      {help.dialog}
    </div>
  )
}

/** Open the menu the way a keyboard user would. */
function openMenu(frame: HTMLElement): Promise<void> {
  const button = frame.querySelector<HTMLElement>('[data-app-rail-item="account"]')
  button?.focus()
  button?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
  return new Promise((resolve) => setTimeout(resolve, 300))
}

export const signedIn = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <RailShell height={120} />
})
export const signedOut = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: SIGNED_OUT },
  render: () => <RailShell height={120} />
})
/** Settings is the open page: the avatar's own fill strengthens, with no tile behind it. */
export const signedInActive = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <RailShell height={120} settingsActive />
})
export const signedOutActive = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: SIGNED_OUT },
  render: () => <RailShell height={120} settingsActive />
})
export const setupSignedIn = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <RailShell height={120} milestones={SETUP} />
})
export const setupSignedOut = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: SIGNED_OUT },
  render: () => <RailShell height={120} milestones={SETUP} />
})

export const signedInOpen = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <RailShell />,
  interact: openMenu
})
export const signedOutOpen = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: SIGNED_OUT },
  render: () => <RailShell />,
  interact: openMenu
})
export const setupOpen = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <RailShell milestones={SETUP} />,
  interact: openMenu
})
export const setupSignedOutOpen = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: SIGNED_OUT },
  render: () => <RailShell milestones={SETUP} />,
  interact: openMenu
})
export const longNameOpen = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: LONG },
  render: () => <RailShell />,
  interact: openMenu
})
/** A short window: the menu scrolls within it instead of running off screen. */
export const shortWindowOpen = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <RailShell height={320} />,
  interact: openMenu
})

/** The whole rail: the account button is pinned at the bottom; a short window folds destinations into More. */
function FullRail({ height }: { height: number }): React.JSX.Element {
  return (
    <div className="flex" style={{ height }}>
      {/* The app's left column is a fixed-width flex column; the rail fills its height. */}
      <div className="flex w-10 shrink-0 flex-col">
        <AppRail listVisible />
      </div>
      <div className="flex-1 bg-background" />
    </div>
  )
}
export const railTall = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: ALEX },
  render: () => <FullRail height={420} />
})
export const railShort = defineFixture({
  width: 300,
  store: { roanProfileAuthStatus: SIGNED_OUT },
  render: () => <FullRail height={170} />
})

const SettingsPage = React.lazy(() => import('../settings/Settings'))

/** The rail next to the page area, mounting the real Settings page the way the app shell does. */
function RailWithPage(): React.JSX.Element {
  const activeView = useAppStoreKey('activeView')
  return (
    <div className="flex" style={{ height: 640 }}>
      <div className="flex w-10 shrink-0 flex-col">
        <AppRail listVisible />
      </div>
      <div data-fixture-active-view={activeView} className="flex min-w-0 flex-1 flex-col">
        {activeView === 'settings' ? (
          // The app shell provides the confirmation dialog Settings uses for unsaved changes.
          <ConfirmationDialogProvider>
            <React.Suspense fallback={null}>
              <SettingsPage />
            </React.Suspense>
          </ConfirmationDialogProvider>
        ) : (
          <div className="p-4 text-sm text-muted-foreground">Workspaces</div>
        )}
      </div>
    </div>
  )
}
/** Signed in; Sign out's IPC is stubbed to sign the window out, the only thing faked here. */
export const railWithPage = defineFixture({
  width: 900,
  store: {
    roanProfileAuthStatus: ALEX,
    signOutCurrentRoanProfile: async () => {
      useAppStore.setState({ roanProfileAuthStatus: SIGNED_OUT })
      return { status: 'signed-out', auth: SIGNED_OUT, activeProfileId: 'fixture', profiles: [] }
    }
  },
  render: () => <RailWithPage />
})

function MemberAccountPreview() {
  React.useEffect(() => clearQuotaPreview, [])
  return <RailShell height={660} />
}

const quotaMenu = (
  state: 'ok' | 'unlimited',
  amounts: string,
  language: 'zh' | 'en' = 'zh',
  expand = true
) =>
  defineFixture({
    width: 330,
    setup: () =>
      installQuotaPreview(
        state,
        { name: 'Alex', role: 'member', email: 'alex@example.com', live_v1: true },
        'demo.example.com'
      ),
    render: () => <MemberAccountPreview />,
    interact: async (frame) => {
      await setRendererUiLanguage(language)
      await openMenu(frame)
      for (let i = 0; i < 100; ++i) {
        const item = document.querySelector<HTMLElement>('[data-member-quota-account]')
        if (item && item.textContent?.match(/\$|不限|Unlimited/)) {
          if (expand) {
            item.click()
            await checkPreviewDetails(amounts)
          }
          return
        }
        await new Promise((resolve) => setTimeout(resolve, 50))
      }
      throw new Error('Missing member quota in account menu')
    }
  })

export const quotaDetails = quotaMenu('ok', '$50.00,$31.42,$18.58,$21.10,$10.32')
export const quotaUnlimited = quotaMenu('unlimited', '不限,$31.42,$21.10,$10.32')
export const quotaRow = quotaMenu('ok', '', 'zh', false)
export const quotaUnlimitedRow = quotaMenu('unlimited', '', 'zh', false)
export const quotaRowEn = quotaMenu('ok', '', 'en', false)
export const quotaUnlimitedRowEn = quotaMenu('unlimited', '', 'en', false)
