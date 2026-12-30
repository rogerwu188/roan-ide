import React, { useMemo, useRef, useState } from 'react'
import { Settings } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { cn } from '@/lib/class-names'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { DropdownMenu, DropdownMenuTrigger } from '@/components/ui/dropdown-menu'
import { SettingsTooltipLabel } from '@/components/sidebar/chrome/SidebarSettingsHelpMenu'
import type { HelpMenuController } from '@/components/sidebar/chrome/help-menu-controller'
import { lazyWithRetry } from '@/app-shell/startup/lazy-with-retry'
import { useLatchedOpen } from '@/app-shell/root-surfaces/use-latched-open'
import { useAppStore } from '@/store/index'
import {
  refreshRoanAuth,
  roanAuthHost,
  roanAuthIsConnected,
  useRoanAuth
} from '@/components/roan/roan-auth-state'
import { APP_RAIL_ICON_SIZE, APP_RAIL_ICON_STROKE_WIDTH, AppRailButton } from './AppRailButton'

const LazyAppRailAccountMenuContent = lazyWithRetry(
  () =>
    import('./AppRailAccountMenuContent').then((module) => ({
      default: module.AppRailAccountMenuContent
    })),
  { reloadKey: 'app-rail-account-menu-content' }
)

export type AppRailAccount = { name: string; email: string | undefined; initial: string }

async function handleSignOut(): Promise<void> {
  try {
    await window.api.roan.logout()
  } finally {
    // 退出后登录门会接管窗口；同时刷新一次状态，避免菜单残留旧身份。
    await refreshRoanAuth()
  }
}

/**
 * The rail's one bottom button: the ROAN scheduler account avatar (connected) or the Settings gear (not connected),
 * opening one flat menu with the ROAN connection header, switch server / sign in / sign out, Settings and Help rows.
 */
export function AppRailAccountMenu({
  help,
  settingsActive,
  onOpenSettings,
  tabStop
}: {
  /** The rail's one Help owner; its dialog is rendered by the rail, not here. */
  help: HelpMenuController
  settingsActive: boolean
  onOpenSettings: () => void
  tabStop: boolean
}): React.JSX.Element {
  const t = useTranslate()
  const auth = useRoanAuth()
  const status = auth.status
  const connected = roanAuthIsConnected(status)
  const serverLabel = roanAuthHost(status?.baseUrl)
  const account = useMemo<AppRailAccount | null>(() => {
    if (!connected) {
      return null
    }
    const email = status?.me?.email?.trim() || undefined
    const name = status?.me?.name?.trim() || email || t('roan.signedIn', 'Signed in')
    const initial = (Array.from(name)[0] ?? '?').toLocaleUpperCase()
    return { name, email, initial }
  }, [connected, status, t])

  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const viewAtOpenRef = useRef<string | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const hasOpenedMenu = useLatchedOpen(menuOpen)

  const settingsLabel = t('auto.components.sidebar.SidebarSettingsHelpMenu.a428c25998', 'Settings')
  const label = account ? t('appRail.account', 'Account') : settingsLabel

  // The avatar has no tile or ring: its fill strengthens on hover, open and active.
  const face = account ? (
    <span
      aria-hidden
      className={cn(
        'flex size-5 shrink-0 items-center justify-center rounded-full bg-foreground/15 text-[10px] font-semibold text-foreground transition-colors',
        'group-hover:bg-foreground/25 group-aria-expanded:bg-foreground/25 group-aria-[current=page]:bg-foreground/25',
        // Forced colors drop the fill, so outline the circle and mark open/active with the system highlight.
        'forced-colors:border forced-colors:border-[CanvasText] forced-colors:group-aria-expanded:border-2 forced-colors:group-aria-expanded:border-[Highlight] forced-colors:group-aria-[current=page]:border-2 forced-colors:group-aria-[current=page]:border-[Highlight]'
      )}
    >
      {account.initial}
    </span>
  ) : (
    <Settings size={APP_RAIL_ICON_SIZE} strokeWidth={APP_RAIL_ICON_STROKE_WIDTH} aria-hidden />
  )

  return (
    <DropdownMenu
      modal={false}
      open={menuOpen}
      onOpenChange={(open) => {
        if (open) {
          viewAtOpenRef.current = useAppStore.getState().activeView
        }
        setMenuOpen(open)
        help.handleMenuOpenChange(open)
      }}
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <AppRailButton
              ref={triggerRef}
              itemId="account"
              label={label}
              active={settingsActive}
              tile={!account}
              className={account ? 'group' : undefined}
              tabStop={tabStop}
              icon={face}
            />
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent side="right" sideOffset={6}>
          <span className="flex max-w-60 items-center gap-1.5">
            {account ? (
              <span className="truncate">
                {t('roan.connectedTo', 'Connected to {{value0}} · {{value1}}', {
                  value0: serverLabel,
                  value1: account.name
                })}
              </span>
            ) : (
              <SettingsTooltipLabel />
            )}
          </span>
        </TooltipContent>
      </Tooltip>
      {hasOpenedMenu ? (
        <React.Suspense fallback={null}>
          <LazyAppRailAccountMenuContent
            connected={connected}
            serverLabel={serverLabel}
            account={account}
            baseUrl={status?.baseUrl ?? null}
            help={help}
            settingsActive={settingsActive}
            settingsLabel={settingsLabel}
            onOpenSettings={onOpenSettings}
            onSignOut={() => void handleSignOut()}
            triggerRef={triggerRef}
            viewAtOpenRef={viewAtOpenRef}
          />
        </React.Suspense>
      ) : null}
    </DropdownMenu>
  )
}
