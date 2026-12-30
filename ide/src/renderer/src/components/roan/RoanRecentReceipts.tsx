import { useTranslate } from '@/i18n/use-translate'
import { receiptLabel } from './task-labels'
import type { RoanReceiptEvent } from '../../../../shared/roan/types'
import { roanUi } from './roan-ui-state'
import { selectRoanProject } from './roan-project-state'
import { formatRoanTime } from '../../../../shared/roan/utc-time'
import { useUtcDay } from './run-clock'

export function RoanRecentReceipts({
  events,
  project
}: {
  events: RoanReceiptEvent[]
  project: string
}) {
  const t = useTranslate()
  const today = useUtcDay()

  return (
    <div className="max-h-40 overflow-auto border-t border-border px-3 py-2">
      <div className="mb-1 text-[11px] font-semibold text-muted-foreground">
        {t('roan.latestReceiptsAllProjects', 'Latest receipts (all projects)')}
      </div>
      {events.length === 0 ? (
        <div className="text-[11px] text-muted-foreground">
          {t('roan.noReceiptsYet', 'No receipts yet')}
        </div>
      ) : (
        <ul className="space-y-1">
          {events.slice(0, 8).map((ev) => (
            <li key={ev.seq} className="break-words text-[11px] text-muted-foreground">
              <span className="mr-1 text-foreground">
                {receiptLabel(ev.type, t) ?? t('roan.update', 'Update')}
              </span>
              {ev.title || t('roan.runUntitled', 'Untitled task')}
              <span className="ml-1 whitespace-nowrap tabular-nums">
                {formatRoanTime(ev.ts, today)}
              </span>
              {ev.branch ? (
                <button
                  type="button"
                  className="block max-w-full break-words text-primary hover:underline"
                  onClick={() => {
                    if (project && ev.project !== project) {
                      selectRoanProject('')
                    }
                    roanUi.selectTask(ev.task_id)
                  }}
                >
                  {t('roan.resultBranch', 'Result branch')}
                </button>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
