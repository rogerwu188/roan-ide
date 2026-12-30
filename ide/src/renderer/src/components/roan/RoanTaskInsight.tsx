import { useTranslate } from '@/i18n/use-translate'
import React from 'react'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { taskInsight } from './roan-pool-view'

const TONE = {
  warn: 'text-amber-700 dark:text-amber-400',
  muted: 'text-muted-foreground'
} as const

/** 回执前的简要信息：排队、实际执行、Token、美元估算、转交与上下文恢复。只显示服务端返回的字段。 */
export function RoanTaskInsight({ detail }: { detail: RoanTaskDetail }): React.JSX.Element | null {
  const t = useTranslate()
  const rows = taskInsight(detail, t)
  if (rows.length === 0) {
    return null
  }
  return (
    <section
      className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 rounded-md border border-border px-3 py-2 text-xs"
      data-testid="roan-task-insight"
    >
      {rows.map((row) => (
        <React.Fragment key={row.key}>
          <span className="whitespace-nowrap text-muted-foreground">{row.label}</span>
          <span
            className={`min-w-0 break-words ${row.tone ? TONE[row.tone] : 'text-foreground'}`}
            data-testid={`roan-insight-${row.key}`}
          >
            {row.value}
          </span>
        </React.Fragment>
      ))}
    </section>
  )
}
