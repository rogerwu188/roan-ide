import React, { useEffect } from 'react'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { RoanLoginPanel } from './RoanLoginPanel'
import { RoanNewTaskDialog } from './RoanNewTaskDialog'
import { applyRoanAuthStatus, initRoanAuth, useRoanAuth } from './roan-auth-state'
import { getRoanUiState, roanUi, useRoanUi, type RoanTab } from './roan-ui-state'

/** ROAN 浮层根：登录后挂载，负责默认打开工作台、⌘N / 菜单事件与新建任务/重新登录弹窗。 */
export function RoanRoot(): React.JSX.Element {
  const ui = useRoanUi()
  const { status } = useRoanAuth()

  useEffect(() => {
    initRoanAuth()
    roanUi.openPanel(getRoanUiState().tab)
  }, [])

  useEffect(() => {
    const offMenuNewTask = window.api.ui.onRoanNewTask?.(() => roanUi.openNewTask())
    const offMenuTab = window.api.ui.onRoanOpenTab?.((tab) => roanUi.openPanel(tab))
    // 兜底监听窗口按键：主进程菜单未接管时 Cmd/Ctrl+N 仍打开新建任务。
    const onKeyDown = (event: KeyboardEvent): void => {
      const mod = event.metaKey || event.ctrlKey
      if (!mod || event.altKey || event.shiftKey) return
      if (event.key.toLowerCase() !== 'n') return
      if (event.target instanceof HTMLElement && event.target.isContentEditable) return
      event.preventDefault()
      event.stopPropagation()
      roanUi.openNewTask()
    }
    window.addEventListener('keydown', onKeyDown, true)
    return () => {
      offMenuNewTask?.()
      offMenuTab?.()
      window.removeEventListener('keydown', onKeyDown, true)
    }
  }, [])

  return (
    <>
      {ui.loginOpen ? (
        <div
          className="fixed inset-0 z-[90] flex items-center justify-center bg-black/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-label="登录 ROAN 调度中心"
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
export function openRoanNewTask(seed?: { prompt?: string; title?: string; continueFrom?: string }): void {
  roanUi.openNewTask(seed ?? {})
}

/** 打开 ROAN 工作台（默认任务页）。 */
export function openRoanWorkbench(tab: RoanTab = 'tasks'): void {
  roanUi.openPanel(tab)
}
