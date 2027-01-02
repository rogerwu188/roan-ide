import { useEffect, useState } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { useRoanAuth } from '@/components/roan/roan-auth-state'
import {
  modelGroups,
  modelMatchesAdapter,
  taskModelText,
  type RoanModelGroup
} from '../../../../../shared/roan/task-model'
import type { PoolProvider } from '../../../../../shared/roan/pool-selection'
import type { TuiAgent } from '../../../../../shared/agent-launch/catalog/tui-agent'
import type { AgentPickerDraft } from '../../../../../shared/agent-launch/picker/agent-launch-picker'

export type WorkspacePoolModelGroup = RoanModelGroup & { agent: PoolProvider }
export function useWorkspacePoolModels(agents: readonly TuiAgent[] | null | undefined) {
  const { status } = useRoanAuth()
  const scope = agents ? JSON.stringify([status?.baseUrl, status?.reviewOwner, agents]) : null
  const [result, setResult] = useState<{ scope: string; groups: RoanModelGroup[] }>()
  useEffect(() => {
    if (!scope || !window.api?.roan?.listModels) {
      return
    }
    let stale = false
    void window.api.roan
      .listModels()
      .then((res) => {
        if (!stale) {
          setResult({ scope, groups: res.ok ? modelGroups(res.models) : [] })
        }
      })
      .catch(() => {
        if (!stale) {
          setResult({ scope, groups: [] })
        }
      })
    return () => {
      stale = true
    }
  }, [scope])
  if (!agents) {
    return undefined
  }
  const groups: WorkspacePoolModelGroup[] = []
  for (const agent of agents) {
    if (agent !== 'claude' && agent !== 'codex') {
      continue
    }
    const adapter = agent === 'claude' ? 'claude_code' : agent
    const group =
      result?.scope === scope ? result?.groups.find((g) => g.adapter === adapter) : undefined
    if (result?.scope === scope && result?.groups.length && !group) {
      continue
    }
    groups.push({
      agent,
      adapter,
      label: group?.label ?? (agent === 'claude' ? 'Claude' : 'Codex'),
      options: group?.options.filter(modelMatchesAdapter) ?? []
    })
  }
  return groups
}

export function WorkspacePoolModels({
  groups,
  agent,
  draft,
  pick
}: {
  groups: WorkspacePoolModelGroup[]
  agent: TuiAgent | null
  draft?: AgentPickerDraft
  pick: (agent: TuiAgent | null, surface?: 'chat', draft?: AgentPickerDraft) => void
}): React.JSX.Element {
  const t = useTranslate()
  const current = groups.find((g) => g.agent === agent)
  const text = taskModelText(t)
  return (
    <div className="flex flex-wrap items-end gap-2">
      <div className="flex flex-1 flex-wrap gap-1">
        {[
          ...groups.map((g) => ({ id: g.agent as PoolProvider | null, label: g.label })),
          { id: null, label: t('auto.components.agent.AgentCombobox.986f946354', 'Blank Terminal') }
        ].map(({ id, label }) => (
          <button
            type="button"
            key={id ?? 'blank'}
            aria-pressed={agent === id}
            className="rounded-md border px-3 py-2 text-xs aria-pressed:bg-primary aria-pressed:text-primary-foreground"
            onClick={() => {
              if (id !== agent) {
                pick(id, id ? 'chat' : undefined)
              }
            }}
          >
            {label}
          </button>
        ))}
      </div>
      {current && (
        <label className="flex max-w-full flex-col gap-1 text-xs text-muted-foreground">
          {text.label}
          <select
            className="max-w-full rounded-md border bg-background p-2 text-sm text-foreground"
            value={draft?.choices.model ?? ''}
            onChange={(e) => {
              const model = e.target.value
              pick(current.agent, 'chat', {
                agent: current.agent,
                surface: 'chat',
                choices: model ? { model } : {}
              })
            }}
          >
            <option value="">{text.auto}</option>
            {current.options.map((o) => (
              <option value={o.value} key={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </label>
      )}
    </div>
  )
}
