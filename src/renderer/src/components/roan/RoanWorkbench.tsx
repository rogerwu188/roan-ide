import React, { useEffect } from 'react'
import { X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/class-names'
import { RoanDiffView } from './RoanDiffView'
import { RoanSettingsPanel } from './RoanSettingsPanel'
import { RoanTaskPanel } from './RoanTaskPanel'
import { RoanWorkersPanel } from './RoanWorkersPanel'
import { applyRoanAuthStatus, roanAuthHost, useRoanAuth } from './roan-auth-state'
import { refreshRoanProjects, resetRoanProjects } from './roan-project-state'
import { roanUi, useRoanUi, type RoanTab } from './roan-ui-state'

const TABS: { id: RoanTab; label: string }[] = [
  { id: 'tasks', label: '任务' },
  { id: 'workers', label: '算力池' },
  { id: 'settings', label: '设置' }
]

/** ROAN 工作台：登录后的默认主界面（任务 / 算力池 / 设置），只占据右侧内容区，保留左侧导航与底部状态栏。 */
export function RoanWorkbench(): React.JSX.Element | null {
  const ui = useRoanUi()
  const { status } = useRoanAuth()
  const connected = Boolean(status?.configured && status.me)
  useEffect(() => {
    if (connected) {
      void refreshRoanProjects()
    } else if (status && !status.configured) {
      resetRoanProjects()
    }
  }, [connected, status])
  if (!ui.panelOpen) {
    return null
  }
  return (
    <div
      className="absolute inset-0 z-20 flex min-h-0 flex-col bg-background text-foreground"
      role="region"
      aria-label="ROAN 工作台"
      data-testid="roan-workbench"
    >
      <header className="flex shrink-0 items-center gap-3 border-b border-border px-4 py-2.5">
        <div className="flex size-7 shrink-0 items-center justify-center rounded-md bg-primary font-mono text-xs font-bold text-primary-foreground">
          &gt;_
        </div>
        <div className="min-w-0 flex-1">
          <div className="text-sm font-semibold">ROAN 工作台</div>
          <div className="truncate text-[11px] text-muted-foreground" data-testid="roan-workbench-account">
            {connected && status
              ? `${status.me?.name || '已登录'}${status.me?.role_label ? ` · ${status.me.role_label}` : ''} · ${roanAuthHost(status.baseUrl)}`
              : '未连接调度中心'}
          </div>
        </div>
        <nav className="flex items-center gap-1 rounded-lg bg-muted p-0.5" aria-label="ROAN 工作台导航">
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

      <div className="flex min-h-0 flex-1 flex-col p-4">
        {ui.diff ? (
          <RoanDiffView taskId={ui.diff.taskId} refName={ui.diff.ref} label={ui.diff.label} />
        ) : ui.tab === 'tasks' ? (
          <RoanTaskPanel />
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
