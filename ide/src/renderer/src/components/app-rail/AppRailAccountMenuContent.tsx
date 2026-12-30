import { RoanLanguagePicker } from '../roan/RoanLanguagePicker'
import { useTranslate } from '@/i18n/use-translate'
import React, { useState } from 'react'
import { Loader2, LogIn, LogOut, Server, Settings } from 'lucide-react'
import { toast } from 'sonner'
import { useAppStore } from '@/store/index'
import { cn } from '@/lib/class-names'
import { useOptionalShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import {
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuShortcut
} from '@/components/ui/dropdown-menu'
import type { HelpMenuController } from '@/components/sidebar/chrome/help-menu-controller'
import { roanUi } from '@/components/roan/roan-ui-state'
import { refocusTriggerIfFocusLost } from './app-rail-menu-focus'
import type { AppRailAccount } from './AppRailAccountMenu'

export type AppRailAccountMenuContentProps = {
  connected: boolean
  serverLabel: string
  account: AppRailAccount | null
  baseUrl: string | null
  help: HelpMenuController
  settingsActive: boolean
  settingsLabel: string
  onOpenSettings: () => void
  onSignOut: () => void
  triggerRef: React.RefObject<HTMLButtonElement | null>
  viewAtOpenRef: React.RefObject<string | null>
}

export function AppRailAccountMenuContent({
  connected,
  serverLabel,
  account,
  baseUrl,
  help,
  settingsActive,
  settingsLabel,
  onOpenSettings,
  onSignOut,
  triggerRef,
  viewAtOpenRef
}: AppRailAccountMenuContentProps): React.JSX.Element {
  const t = useTranslate()

  const [startingWebAuth, setStartingWebAuth] = useState(false)
  const settingsShortcut = useOptionalShortcutLabel('app.settings')

  // ROAN IDE 只有一种登录：调度中心网页授权（/admin/connect/ide）。直接调用现有网页授权流程。
  const handleSignIn = async (): Promise<void> => {
    if (startingWebAuth) {
      return
    }
    setStartingWebAuth(true)
    try {
      const res = await window.api.roan.startWebAuth(baseUrl ?? undefined)
      if (!res.ok) {
        toast.error(t('roan.cantStartBrowserAuthorization', 'Can’t start browser authorization'), {
          description: res.errorMsg || res.errorCode
        })
      }
    } catch (error) {
      toast.error(t('roan.cantStartBrowserAuthorization', 'Can’t start browser authorization'), {
        description: error instanceof Error ? error.message : String(error)
      })
    }
    setStartingWebAuth(false)
  }

  return (
    <DropdownMenuContent
      side="right"
      align="end"
      sideOffset={8}
      className="w-64"
      onCloseAutoFocus={(event) => {
        // Why: Settings and Keyboard Shortcuts open the settings page, which focuses its search (or the deep-linked
        // pane). Radix refocuses the trigger in a timeout after closing, which could land after the page's own
        // focus; yielding lets the page keep it.
        if (
          useAppStore.getState().activeView === 'settings' &&
          viewAtOpenRef.current !== 'settings'
        ) {
          event.preventDefault()
        }
        // If nothing took focus a frame later, hand it back to the button: a deep link (Keyboard Shortcuts) turns
        // off the page's search autofocus and its pane takes none, and a click on blank space leaves the body.
        refocusTriggerIfFocusLost(triggerRef.current)
      }}
    >
      {connected && account ? (
        <>
          <div
            className="flex min-w-0 items-center gap-2 px-1.5 py-1.5"
            data-testid="roan-account-connected"
          >
            <span
              aria-hidden
              className={cn(
                'flex shrink-0 items-center justify-center rounded-full bg-foreground/15 font-semibold text-foreground size-5 text-[10px]'
              )}
            >
              {account.initial}
            </span>
            <div className="min-w-0">
              <div
                className="break-words text-[13px] font-medium"
                title={t('roan.connectedTo', 'Connected to {{value0}} · {{value1}}', {
                  value0: serverLabel,
                  value1: account.name
                })}
              >
                {t('roan.connectedTo', 'Connected to {{value0}} · {{value1}}', {
                  value0: serverLabel,
                  value1: account.name
                })}
              </div>
            </div>
          </div>
          <DropdownMenuSeparator />
          <DropdownMenuItem
            data-testid="roan-account-switch-server"
            onSelect={() => roanUi.openLogin()}
          >
            <Server className="size-3.5" />
            {t('roan.switchServer', 'Switch server')}
          </DropdownMenuItem>
          <DropdownMenuItem data-testid="roan-account-sign-out" onSelect={onSignOut}>
            <LogOut className="size-3.5" />
            {t('roan.signOut', 'Sign out')}
          </DropdownMenuItem>
        </>
      ) : (
        <DropdownMenuItem
          data-testid="roan-account-sign-in"
          disabled={startingWebAuth}
          onSelect={() => void handleSignIn()}
        >
          {startingWebAuth ? (
            <Loader2 className="size-3.5 animate-spin" />
          ) : (
            <LogIn className="size-3.5" />
          )}
          {startingWebAuth
            ? t('roan.openingBrowser', 'Opening browser…')
            : t('roan.signIn', 'Sign in')}
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
      <RoanLanguagePicker />
      <DropdownMenuSeparator />
      <DropdownMenuItem
        onSelect={onOpenSettings}
        aria-current={settingsActive ? 'page' : undefined}
      >
        <Settings className="size-3.5" />
        {settingsLabel}
        {settingsShortcut ? <DropdownMenuShortcut>{settingsShortcut}</DropdownMenuShortcut> : null}
      </DropdownMenuItem>
      <DropdownMenuSeparator />
      {help.items}
    </DropdownMenuContent>
  )
}
