import { ConversationReminders } from '../activity/conversations/ConversationReminders'
import { RoanTransferStatus } from './RoanTransferStatus'
import { RoanSiteSwitchPrompt } from './RoanSiteSwitchPrompt'
import { useTranslate } from '@/i18n/use-translate'
import React, { useEffect } from 'react'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { onWorkspaceActivation } from '@/lib/workspace/activation/workspace-activation-signal'
import { RoanLoginPanel } from './RoanLoginPanel'
import { RoanNewTaskDialog } from './RoanNewTaskDialog'
import { applyRoanAuthStatus, initRoanAuth, useRoanAuth } from './roan-auth-state'
import { roanUi, useRoanUi, type RoanTab } from './roan-ui-state'

const ConversationCenter = React.lazy(() => import('../activity/conversations/ConversationCenter'))

/** 桌面菜单和弹窗。键盘事件由应用快捷键系统统一处理。 */
export function RoanRoot(): React.JSX.Element {
  const t = useTranslate()

  const [chatFocus, setChatFocus] = React.useState<string | null>(null)
  useEffect(() => {
    const show = (event: Event) => setChatFocus((event as CustomEvent<string>).detail || '')
    window.addEventListener('roan:show-conversations', show)
    return () => window.removeEventListener('roan:show-conversations', show)
  }, [])
  const ui = useRoanUi()
  const { status } = useRoanAuth()

  useEffect(() => {
    initRoanAuth()
  }, [])

  // The workbench covers the workspace, so opening or creating one has to uncover it.
  useEffect(() => onWorkspaceActivation(roanUi.closePanel), [])
  const creatingWorkspace = useAppStoreKey('activePendingCreationId', Boolean)
  useEffect(() => {
    if (creatingWorkspace) {
      roanUi.closePanel()
    }
  }, [creatingWorkspace])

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
      <ConversationReminders owner={status?.reviewOwner} />
      {chatFocus !== null && (
        <React.Suspense fallback={null}>
          <ConversationCenter
            key={status?.reviewOwner}
            owner={status?.reviewOwner}
            focus={chatFocus}
            close={() => setChatFocus(null)}
          />
        </React.Suspense>
      )}
      <RoanTransferStatus key={status?.reviewOwner} owner={status?.reviewOwner} />
      <RoanSiteSwitchPrompt />
      {ui.loginOpen ? (
        <div
          className="fixed inset-0 z-[90] flex items-center justify-center bg-black/50 p-4"
          role="dialog"
          aria-modal="true"
          aria-label={t('roan.signInToROANOS308', 'Sign in to ROAN OS')}
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) {
              void window.api.roan.cancelWebAuth()
              roanUi.closeLogin()
            }
          }}
        >
          <div className="relative w-full max-w-md">
            <Button
              type="button"
              size="icon-xs"
              variant="ghost"
              className="absolute right-2 top-2 z-10"
              onClick={() => {
                void window.api.roan.cancelWebAuth()
                roanUi.closeLogin()
              }}
            >
              <X className="size-4" />
            </Button>
            <RoanLoginPanel
              key={ui.loginSite}
              loginSite={ui.loginSite}
              auth={status}
              autoFocus
              onCancel={() => roanUi.closeLogin()}
              onAuth={(next) => {
                applyRoanAuthStatus(next)
                roanUi.closeLogin(true)
              }}
            />
          </div>
        </div>
      ) : null}

      {ui.newTask.open ? <RoanNewTaskDialog /> : null}
    </>
  )
}

/** 打开新建任务对话框。 */
export function openRoanNewTask(seed?: {
  prompt?: string
  title?: string
  continueFrom?: string
}): void {
  if (seed) {
    roanUi.openNewTask(seed)
  } else {
    roanUi.openPool()
  }
}

/** 打开 ROAN 工作台（默认任务页）。 */
export function openRoanWorkbench(tab: RoanTab = 'tasks'): void {
  roanUi.openPanel(tab)
}
