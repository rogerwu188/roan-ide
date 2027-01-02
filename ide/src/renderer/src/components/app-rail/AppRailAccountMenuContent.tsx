import { RoanLanguagePicker } from '../roan/RoanLanguagePicker'
import type { QuotaReading } from '../roan/member-quota'
import { AccountQuotaItem } from '../roan/MemberQuotaDetails'
import { useTranslate } from '@/i18n/use-translate'
import React from 'react'
import { LogIn, LogOut, Plus, Settings } from 'lucide-react'
import { RoanAccountChoices } from '../roan/RoanAccountChoices'
import { useAppStore } from '@/store/index'
import { cn } from '@/lib/class-names'
import { useOptionalShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import {
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuShortcut
} from '@/components/ui/dropdown-menu'
import {
  MilestonesMenuItem,
  type HelpMenuController,
  type SetupMilestones
} from '@/components/sidebar/chrome/help-menu-controller'
import { roanUi } from '@/components/roan/roan-ui-state'
import { refocusTriggerIfFocusLost } from './app-rail-menu-focus'
import type { AppRailAccount } from './AppRailAccountMenu'

export type AppRailAccountMenuContentProps = {
  quota?: QuotaReading | null
  quotaOwner?: string
  connected: boolean
  serverLabel: string
  account: AppRailAccount | null
  help: HelpMenuController
  milestones: SetupMilestones | null
  settingsActive: boolean
  settingsLabel: string
  onOpenSettings: () => void
  onSignOut: () => void
  triggerRef: React.RefObject<HTMLButtonElement | null>
  viewAtOpenRef: React.RefObject<string | null>
}

export function AppRailAccountMenuContent({
  quota,
  quotaOwner,
  connected,
  serverLabel,
  account,
  help,
  milestones,
  settingsActive,
  settingsLabel,
  onOpenSettings,
  onSignOut,
  triggerRef,
  viewAtOpenRef
}: AppRailAccountMenuContentProps): React.JSX.Element {
  const t = useTranslate()

  const settingsShortcut = useOptionalShortcutLabel('app.settings')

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
              <div className="break-words text-sm font-medium">{serverLabel}</div>
              <div className="break-all text-xs text-muted-foreground">
                {account.email ?? account.name}
              </div>
            </div>
          </div>
          {quota && quotaOwner && (
            <AccountQuotaItem key={quotaOwner} quota={quota} owner={quotaOwner} />
          )}
          <DropdownMenuSeparator />
          <RoanAccountChoices />
          <DropdownMenuItem data-testid="roan-account-add" onSelect={() => roanUi.openLogin()}>
            <Plus className="size-3.5" />
            {t('roan.addSiteAccount', 'Add another account')}
          </DropdownMenuItem>
          <DropdownMenuItem data-testid="roan-account-sign-out" onSelect={onSignOut}>
            <LogOut className="size-3.5" />
            {t('roan.signOut', 'Sign out')}
          </DropdownMenuItem>
        </>
      ) : (
        <DropdownMenuItem data-testid="roan-account-sign-in" onSelect={() => roanUi.openLogin()}>
          <LogIn className="size-3.5" />
          {t('roan.signIn', 'Sign in')}
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator />
      <RoanLanguagePicker />
      <DropdownMenuSeparator />
      {milestones ? <MilestonesMenuItem milestones={milestones} progress="badge" /> : null}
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
