import { useTranslate } from '@/i18n/use-translate'
import React, { useLayoutEffect } from 'react'
import { usePoolEntry } from './use-pool-entry'
import type { ChatDraft } from './project-chat'
import { RoanMarkTile } from '@/components/icons/RoanMark'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/class-names'
import { RoanDiffView } from './RoanDiffView'
import { RoanSettingsPanel } from './RoanSettingsPanel'
import { RoanTaskPanel } from './RoanTaskPanel'
import { RoanWorkersPanel } from './RoanWorkersPanel'
import { applyRoanAuthStatus, roanIdentityLabel, useRoanAuth } from './roan-auth-state'
import {
  getRoanProjectState,
  refreshRoanProjects,
  resetRoanProjects,
  useRoanProjects
} from './roan-project-state'
import { roanUi, useRoanUi, type RoanTab } from './roan-ui-state'

export function RoanWorkbench(): React.JSX.Element | null {
  const t = useTranslate()
  const tabs: { id: RoanTab; label: string }[] = [
    {
      id: 'tasks',
      label: t('roan.tasks483', 'Tasks')
    },
    {
      id: 'workers',
      label: t('roan.computePool', 'Compute pool')
    },
    {
      id: 'settings',
      label: t('roan.settings', 'Settings')
    }
  ]

  const ui = useRoanUi()
  const projects = useRoanProjects()
  const { status } = useRoanAuth()
  const connected = Boolean(status?.configured && status.me)
  const account = status?.me?.email || status?.me?.name
  const server = status?.baseUrl
  const owner = status?.reviewOwner
  const drafts = React.useMemo(() => new Map<string, ChatDraft>(), [server, account, owner])
  useLayoutEffect(() => {
    resetRoanProjects()
    roanUi.selectTask(null)
    if (connected) {
      void refreshRoanProjects()
    }
  }, [account, server, connected, owner])
  usePoolEntry(ui, projects, owner, drafts)
  useLayoutEffect(() => {
    // 切换账号时，上一轮渲染的项目快照已失效。
    if (
      connected &&
      !ui.poolEntry &&
      projects === getRoanProjectState() &&
      projects.loaded &&
      !projects.loading &&
      !projects.error
    ) {
      roanUi.projectsReady(projects.current)
    }
  }, [connected, projects, ui.poolEntry])
  if (!ui.panelOpen) {
    return null
  }
  const showProjectHint =
    ui.tab === 'tasks' && !ui.diff && projects.loaded && !projects.error && !projects.current
  return (
    <div
      className="absolute inset-0 z-20 flex min-h-0 flex-col bg-background text-foreground"
      role="region"
      aria-label={t('roan.roanWorkbench', 'ROAN workbench')}
      data-testid="roan-workbench"
    >
      <header className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border px-3 py-2">
        <RoanMarkTile className="size-7 rounded-md" />
        <div className="min-w-0 flex-[1_1_8rem]">
          <div className="break-words text-sm font-semibold">
            {t('roan.roanWorkbench', 'ROAN workbench')}
          </div>
          <div
            className="break-words text-[11px] text-muted-foreground"
            title={connected && status ? roanIdentityLabel(status, t) : undefined}
            data-testid="roan-workbench-account"
          >
            {connected && status
              ? roanIdentityLabel(status, t)
              : t('roan.disconnectedFromROANOS', 'Disconnected from ROAN OS')}
          </div>
        </div>
        <nav
          className="flex flex-wrap items-center gap-1 rounded-lg bg-muted p-0.5"
          aria-label={t('roan.roanWorkbenchNavigation', 'ROAN workbench navigation')}
        >
          {tabs.map((tab) => (
            <button
              key={tab.id}
              type="button"
              data-testid={`roan-tab-${tab.id}`}
              aria-current={ui.tab === tab.id ? 'page' : undefined}
              onClick={() => roanUi.setTab(tab.id)}
              className={cn(
                'rounded-md px-2.5 py-1 text-xs font-medium transition-colors',
                ui.tab === tab.id
                  ? 'bg-background text-foreground shadow-sm'
                  : 'text-muted-foreground hover:text-foreground'
              )}
            >
              {tab.label}
            </button>
          ))}
        </nav>
        <Button
          type="button"
          size="xs"
          data-testid="roan-new-task"
          disabled={!connected}
          onClick={() => roanUi.openNewTask()}
        >
          {t('roan.newTask', 'New task')}
        </Button>
        <Button
          type="button"
          size="icon-xs"
          variant="ghost"
          title={t('roan.backToWorkspace', 'Back to workspace')}
          aria-label={t('roan.backToWorkspace', 'Back to workspace')}
          data-testid="roan-workbench-close"
          onClick={() => roanUi.closePanel()}
        >
          <X className="size-4" />
        </Button>
      </header>

      <div className="flex min-h-0 flex-1 flex-col p-2 sm:p-4">
        {showProjectHint ? (
          <p className="mb-2 text-xs text-muted-foreground">
            {projects.projects.length
              ? t(
                  'roan.selectAROANOSProjectOrCreateOne',
                  'Select a ROAN OS project or create one under New task.'
                )
              : t(
                  'roan.createAROANOSProjectToGroupYour',
                  'Create a ROAN OS project to group your tasks.'
                )}
          </p>
        ) : null}
        {ui.diff ? (
          <RoanDiffView target={ui.diff} />
        ) : ui.tab === 'tasks' && ui.poolEntry && owner && !projects.error ? (
          <div role="status" className="m-auto text-xs text-muted-foreground">
            {t('roan.checkingAccountAndProject', 'Checking account and project…')}
          </div>
        ) : ui.tab === 'tasks' ? (
          <RoanTaskPanel
            onNewConversation={() => roanUi.openPool()}
            drafts={drafts}
            key={JSON.stringify([server, account, owner])}
          />
        ) : ui.tab === 'workers' ? (
          <RoanWorkersPanel />
        ) : (
          <RoanSettingsPanel
            auth={status}
            onAuth={(next) => {
              applyRoanAuthStatus(next)
            }}
          />
        )}
      </div>
    </div>
  )
}
