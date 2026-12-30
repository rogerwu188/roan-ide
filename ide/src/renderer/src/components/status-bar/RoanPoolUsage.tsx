import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { useTranslate } from '@/i18n/use-translate'
import { useEffect, useState } from 'react'
import { pollRoan } from '@/components/roan/roan-poll'
import { poolUsage } from '@/components/roan/roan-pool-view'
import { roanUi } from '@/components/roan/roan-ui-state'
import { ClaudeIcon, OpenAIIcon } from './accounts/provider-icons'

type Usage = ReturnType<typeof poolUsage>

export function RoanPoolUsage(): React.JSX.Element {
  const t = useTranslate()
  const number = uiNumberFormat()

  const [usage, setUsage] = useState<Usage | 'loading' | 'error'>('loading')
  useEffect(
    () =>
      pollRoan(async () => {
        try {
          const res = await window.api.roan.listWorkers()
          setUsage(res.ok && Array.isArray(res.workers) ? poolUsage(res.workers) : 'error')
        } catch {
          setUsage('error')
        }
      }, 10_000),
    []
  )

  const label =
    typeof usage === 'string'
      ? usage === 'loading'
        ? t('roan.loadingComputePool', 'Loading compute pool')
        : t('roan.computePoolUnavailable', 'Compute pool unavailable')
      : usage
          .map(({ adapter, running, total, exhausted }) =>
            t('roan.slotsInUse', '{{value0}} · {{value1}}/{{value2}} slots in use{{value3}}', {
              value0: adapter === 'claude_code' ? 'Claude Code' : 'Codex',
              value1: number.format(running),
              value2: number.format(total),
              value3: exhausted ? t('roan.quotaExhaustedSuffix', ', quota exhausted') : ''
            })
          )
          .join(' · ')
  return (
    <div className="flex flex-1 items-center text-xs">
      <button
        type="button"
        data-testid="roan-pool-usage"
        title={label}
        aria-label={t('roan.viewComputePool', 'View compute pool · {{value0}}', {
          value0: label
        })}
        className="inline-flex h-5 cursor-pointer items-center gap-3 whitespace-nowrap rounded px-1 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
        onClick={() => roanUi.openPanel('workers')}
      >
        {typeof usage === 'string' ? (
          label
        ) : (
          <>
            <span>{t('roan.slotsInUse697', 'Slots in use')}</span>
            {usage.map(({ adapter, running, total, exhausted }) => (
              <span
                key={adapter}
                className="inline-flex items-center gap-1 tabular-nums text-foreground"
              >
                {adapter === 'claude_code' ? <ClaudeIcon size={14} /> : <OpenAIIcon size={14} />}
                {number.format(running)}/{number.format(total)}
                {exhausted && (
                  <span className="text-amber-700 dark:text-amber-400">
                    {t('roan.quotaExhausted', 'Quota exhausted')}
                  </span>
                )}
              </span>
            ))}
          </>
        )}
      </button>
    </div>
  )
}
