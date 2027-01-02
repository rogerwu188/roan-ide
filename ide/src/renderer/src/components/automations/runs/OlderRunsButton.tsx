import { ChevronDown, ChevronUp } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import type { AutomationRun } from '../../../../../shared/automations/history/automation-run'

export function recentAutomationRuns<T extends Pick<AutomationRun, 'status' | 'waiting'>>(
  runs: T[]
): T[] {
  return runs.filter(
    (run, index) =>
      index < 10 ||
      Boolean(run.waiting) ||
      run.status === 'pending' ||
      run.status === 'dispatching' ||
      run.status === 'dispatched'
  )
}

export function OlderRunsButton({
  expanded,
  count,
  onToggle
}: {
  expanded: boolean
  count: number
  onToggle: () => void
}): React.JSX.Element {
  const t = useTranslate()
  const Icon = expanded ? ChevronUp : ChevronDown
  return (
    <button
      type="button"
      className="flex shrink-0 items-center justify-center gap-1 border-t px-3 py-2 text-xs text-muted-foreground hover:bg-accent hover:text-foreground"
      aria-expanded={expanded}
      onClick={onToggle}
    >
      <Icon className="size-3.5" />
      {expanded
        ? t('automationHistory.hide', 'Hide older runs')
        : t('automationHistory.show', 'Show older runs ({{total}})', { total: count })}
    </button>
  )
}
