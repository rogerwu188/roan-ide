import React, { useState } from 'react'
import { toast } from 'sonner'
import { lazyWithRetry } from '@/app-shell/startup/lazy-with-retry'
import { useMountedRef } from '@/hooks/useMountedRef'
import { useTranslate } from '@/i18n/use-translate'
import { readIpcErrorDetail } from '@/runtime/errors/ipc-error'

const LazyHelpMenuItems = lazyWithRetry(
  () => import('./HelpMenuItems').then((module) => ({ default: module.HelpMenuItems })),
  { reloadKey: 'help-menu-items' }
)

export type SetupMilestones = { done: number; total: number }

/** Help's menu rows. ROAN IDE：只保留本地功能行，不再有 Orca 云端的反馈 / 外链 / 里程碑入口。 */
export type HelpMenuController = {
  items: React.ReactNode
  handleMenuOpenChange: (open: boolean) => void
}

/** `grouped`: links in one group, then updates + restart (the rail's account menu, which has its own groups above). */
export type HelpMenuDividers = 'default' | 'grouped'

export function useHelpMenuController(
  _milestones: SetupMilestones | null = null,
  dividers: HelpMenuDividers = 'default'
): HelpMenuController {
  const t = useTranslate()
  const [isRestartingRoan, setIsRestartingRoan] = useState(false)
  const lastShowOnboardingAtRef = React.useRef(0)
  const mountedRef = useMountedRef()

  // Owned here, not by the menu items: selecting Restart closes the menu and unmounts the items,
  // so a failure handled there would never clear isRestartingRoan or show the error.
  const handleRestartRoan = (): void => {
    if (isRestartingRoan) {
      return
    }
    setIsRestartingRoan(true)
    toast.info(
      t('auto.components.sidebar.SidebarSettingsHelpMenu.5161eef55d', 'Restarting ROAN IDE…')
    )
    void window.api.app.restart().catch((error) => {
      if (mountedRef.current) {
        setIsRestartingRoan(false)
        toast.error(
          t(
            'auto.components.sidebar.SidebarSettingsHelpMenu.4e8f5710d3',
            "Couldn't restart ROAN IDE."
          ),
          { description: readIpcErrorDetail(error) }
        )
      }
    })
  }

  return {
    items: (
      <React.Suspense fallback={null}>
        <LazyHelpMenuItems
          dividers={dividers}
          isRestartingRoan={isRestartingRoan}
          onRestartRoan={handleRestartRoan}
          lastShowOnboardingAtRef={lastShowOnboardingAtRef}
        />
      </React.Suspense>
    ),
    handleMenuOpenChange: () => {}
  }
}
