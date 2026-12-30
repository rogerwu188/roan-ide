import { useTranslate } from '@/i18n/use-translate'
import React, { useEffect } from 'react'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { RoanLoginPanel } from './RoanLoginPanel'
import { RoanNewTaskDialog } from './RoanNewTaskDialog'
import { applyRoanAuthStatus, initRoanAuth, useRoanAuth } from './roan-auth-state'
import { roanUi, useRoanUi, type RoanTab } from './roan-ui-state'

/** 桌面菜单和弹窗。键盘事件由应用快捷键系统统一处理。 */
export function RoanRoot(): React.JSX.Element {
  const t = useTranslate()

  const ui = useRoanUi()
  const { status } = useRoanAuth()

  useEffect(() => {
    initRoanAuth()
  }, [])

  useEffect(() => {
    const offMenuNewTask = window.api.ui.onRoanNewTask?.(() => roanUi.openPool())
    const offMenuTab = window.api.ui.onRoanOpenTab?.((tab) => roanUi.openPanel(tab))
    return () => {
      offMenuNewTask?.()
      offMenuTab?.()
    }
  }, [])

  return (
    <>
      {ui.loginOpen ? (
        <div
          className="fixed inset-0 z-[90] flex items-center justify-center bg-black/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-label={t('roan.signInToROANOS308', 'Sign in to ROAN OS')}
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) roanUi.closeLogin()
          }}
        >
          <div className="relative">
            <Button
              type="button"
              size="icon-xs"
              variant="ghost"
              className="absolute right-2 top-2 z-10"
              onClick={() => roanUi.closeLogin()}
            >
              <X className="size-4" />
            </Button>
            <RoanLoginPanel
              auth={status}
              autoFocus
              onAuth={(next) => {
                applyRoanAuthStatus(next)
                roanUi.closeLogin()
              }}
            />
          </div>
        </div>
      ) : null}

      {ui.newTask.open ? <RoanNewTaskDialog /> : null}
    </>
  )
}

/** 打开新建任务对话框（登录门保证已登录）。 */
export function openRoanNewTask(seed?: {
  prompt?: string
  title?: string
  continueFrom?: string
}): void {
  if (seed) roanUi.openNewTask(seed)
  else roanUi.openPool()
}

/** 打开 ROAN 工作台（默认任务页）。 */
export function openRoanWorkbench(tab: RoanTab = 'tasks'): void {
  roanUi.openPanel(tab)
}
