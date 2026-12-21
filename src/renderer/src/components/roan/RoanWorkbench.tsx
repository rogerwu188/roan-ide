import React, { useLayoutEffect } from 'react'
import type { ChatDraft } from './project-chat'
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

const TABS: { id: RoanTab; label: string }[] = [
  { id: 'tasks', label: '任务' },
  { id: 'workers', label: '算力池' },
  { id: 'settings', label: '设置' }
]

export function RoanWorkbench(): React.JSX.Element | null {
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
  useLayoutEffect(() => {
    // 切换账号时，上一轮渲染的项目快照已失效。
    if (
      connected &&
      projects === getRoanProjectState() &&
      projects.loaded &&
      !projects.loading &&
      !projects.error
    ) {
      roanUi.projectsReady(projects.current)
    }
  }, [connected, projects])
  if (!ui.panelOpen) {
    return null
  }
  const showProjectHint =
    ui.tab === 'tasks' && !ui.diff && projects.loaded && !projects.error && !projects.current
  return (
    <div
      className="absolute inset-0 z-20 flex min-h-0 flex-col bg-background text-foreground"
      role="region"
      aria-label="ROAN 工作台"
      data-testid="roan-workbench"
    >
      <header className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border px-3 py-2">
        <div className="flex size-7 shrink-0 items-center justify-center rounded-md bg-primary font-mono text-xs font-bold text-primary-foreground">
          &gt;_
        </div>
        <div className="min-w-0 flex-[1_1_8rem]">
          <div className="truncate text-sm font-semibold">ROAN 工作台</div>
          <div
            className="truncate text-[11px] text-muted-foreground"
            title={connected && status ? roanIdentityLabel(status) : undefined}
            data-testid="roan-workbench-account"
          >
            {connected && status ? roanIdentityLabel(status) : '未连接调度中心'}
          </div>
        </div>
        <nav
          className="flex flex-wrap items-center gap-1 rounded-lg bg-muted p-0.5"
          aria-label="ROAN 工作台导航"
        >
          {TABS.map((tab) => (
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
          新建任务
        </Button>
        <Button
          type="button"
          size="icon-xs"
          variant="ghost"
          title="返回工作区"
          aria-label="返回工作区"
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
              ? '选择调度中心项目，或在「新建任务」中创建。'
              : '先新建一个调度中心项目，用来归集任务。'}
          </p>
        ) : null}
        {ui.diff ? (
          <RoanDiffView target={ui.diff} />
        ) : ui.tab === 'tasks' ? (
          <RoanTaskPanel drafts={drafts} key={JSON.stringify([server, account, owner])} />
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
