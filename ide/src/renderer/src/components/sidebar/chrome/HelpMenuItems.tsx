import React from 'react'
import { Keyboard, Loader2, MessageSquareText, RefreshCw, RotateCw, School } from 'lucide-react'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import {
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger
} from '@/components/ui/dropdown-menu'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { FeedbackHelp } from '../sidebar-feedback/FeedbackHelp'
import { showOnboardingFromRenderer } from '../../onboarding/show-onboarding-event'
import { useTranslate } from '@/i18n/use-translate'
import {
  getUpdateCheckClickOptions,
  getUpdateCheckHint
} from '@/app-shell/updates/update-check-click-options'
import type { HelpMenuDividers } from './help-menu-controller'
import { appStoreActions } from '@/store/actions'

const NO_UPDATE_CHECK_MODIFIERS = {
  altKey: false,
  ctrlKey: false,
  metaKey: false,
  shiftKey: false
}

// 反馈说明只提供本地指引，不启动第三方服务。
export function HelpMenuItems({
  dividers,
  isRestartingRoan,
  onRestartRoan,
  lastShowOnboardingAtRef
}: {
  dividers: HelpMenuDividers
  isRestartingRoan: boolean
  onRestartRoan: () => void
  lastShowOnboardingAtRef: React.RefObject<number>
}): React.JSX.Element {
  const t = useTranslate()
  const openSettingsPage = appStoreActions.openSettingsPage
  const openSettingsTarget = appStoreActions.openSettingsTarget
  const updateStatus = useAppStoreKey('updateStatus')
  const updateCheckModifiersRef = React.useRef(NO_UPDATE_CHECK_MODIFIERS)
  const updateCheckHint = getUpdateCheckHint()

  const handleShowOnboarding = (): void => {
    const now = Date.now()
    if (now - lastShowOnboardingAtRef.current < 500) {
      return
    }
    lastShowOnboardingAtRef.current = now
    void showOnboardingFromRenderer()
  }

  const openShortcutsSettings = (): void => {
    openSettingsTarget({ pane: 'shortcuts', repoId: null })
    openSettingsPage()
  }

  const handleCheckForUpdatesPointerDown = (event: React.PointerEvent): void => {
    updateCheckModifiersRef.current = {
      altKey: event.altKey,
      ctrlKey: event.ctrlKey,
      metaKey: event.metaKey,
      shiftKey: event.shiftKey
    }
  }

  const handleCheckForUpdates = (): void => {
    const modifiers = updateCheckModifiersRef.current
    updateCheckModifiersRef.current = NO_UPDATE_CHECK_MODIFIERS
    // 卡片收起时先展开，否则结果出来了也看不到。
    appStoreActions.setUpdateCardCollapsed(false)
    if (updateStatus.state === 'downloading') {
      return
    }
    // 结果由右下角的更新卡片显示：检查中、已是最新版本、检查失败、有新版本。
    void window.api.updater.check(getUpdateCheckClickOptions(modifiers)).catch(() => {})
  }

  // Dividers that only the standalone Help menu shows.
  const innerSeparator = dividers === 'default' ? <DropdownMenuSeparator /> : null

  return (
    <>
      <DropdownMenuItem onSelect={openShortcutsSettings}>
        <Keyboard className="size-3.5" />
        {t('auto.components.sidebar.SidebarSettingsHelpMenu.e565171a7c', 'Keyboard Shortcuts')}
      </DropdownMenuItem>
      {!isWebClientLocation() ? (
        <DropdownMenuSub>
          <DropdownMenuSubTrigger>
            <MessageSquareText className="size-3.5" />
            {t('roan.feedbackGuide', 'Feedback guide')}
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent scrollable className="w-64 max-w-[calc(100vw-2rem)] px-3 pt-3">
            <FeedbackHelp />
          </DropdownMenuSubContent>
        </DropdownMenuSub>
      ) : null}
      {innerSeparator}
      <DropdownMenuItem
        className="whitespace-nowrap"
        onClick={handleShowOnboarding}
        onSelect={handleShowOnboarding}
      >
        <School className="size-3.5" />
        {t('auto.components.sidebar.SidebarSettingsHelpMenu.b7e4d2a19c', 'Onboarding')}
      </DropdownMenuItem>
      <DropdownMenuSeparator />
      <DropdownMenuItem
        data-testid="help-check-for-updates"
        disabled={updateStatus.state === 'checking'}
        onPointerDown={handleCheckForUpdatesPointerDown}
        onSelect={handleCheckForUpdates}
        title={updateCheckHint}
      >
        {updateStatus.state === 'checking' || updateStatus.state === 'downloading' ? (
          <Loader2 className="size-3.5 animate-spin" />
        ) : (
          <RefreshCw className="size-3.5" />
        )}
        {updateStatus.state === 'downloading'
          ? t('roan.downloadingUpdate', 'Downloading update {{value0}}%', {
              value0: Math.round(updateStatus.percent)
            })
          : t('auto.components.sidebar.SidebarSettingsHelpMenu.29c56f30ee', 'Check for Updates')}
      </DropdownMenuItem>
      {innerSeparator}
      <DropdownMenuItem onSelect={onRestartRoan} disabled={isRestartingRoan}>
        <RotateCw className="size-3.5" />
        {t('auto.components.sidebar.SidebarSettingsHelpMenu.ad3d3ed7f1', 'Restart ROAN IDE')}
      </DropdownMenuItem>
    </>
  )
}
