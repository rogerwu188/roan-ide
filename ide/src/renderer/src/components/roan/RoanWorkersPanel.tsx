import React, { useCallback, useEffect, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import type { RoanApi } from '../../../../shared/roan/types'
import { pollRoan } from './roan-poll'
import { useRoanAuth } from './roan-auth-state'
import { poolView } from './roan-pool-view'
import { RoanPoolSummary } from './RoanPoolSummary'

export function RoanWorkersPanel({ compact = false }: { compact?: boolean }): React.JSX.Element {
  const { status } = useRoanAuth()
  return (
    <PoolPanel
      compact={compact}
      key={status?.reviewOwner ?? status?.baseUrl}
      admin={status?.me?.role === 'admin'}
    />
  )
}

function PoolPanel({ admin, compact }: { admin: boolean; compact: boolean }): React.JSX.Element {
  const t = useTranslate()
  const [data, setData] = useState<Awaited<ReturnType<RoanApi['listWorkers']>>>()
  const [error, setError] = useState(false)
  const [loading, setLoading] = useState(false)

  const refresh = useCallback(async () => {
    setLoading(true)
    try {
      const res = await window.api.roan.listWorkers('pool')
      if (res.ok) setData(res)
      setError(!res.ok)
    } catch {
      setError(true)
    } finally {
      setLoading(false)
    }
  }, [])
  useEffect(() => pollRoan(refresh, 10000), [refresh])

  const view = poolView(data?.workers ?? [], data?.summary)
  const number = uiNumberFormat()
  return (
    <div
      className={
        compact
          ? '@container flex min-h-0 flex-1 flex-col gap-2'
          : '@container flex min-h-0 flex-1 flex-col gap-4'
      }
    >
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-muted-foreground">
        {data && (
          <>
            <span>
              {t('roan.poolAvailable', 'Available slots')}{' '}
              <b className="ml-1 font-semibold tabular-nums text-foreground">
                {number.format(view.counts.idle)} / {number.format(view.counts.total)}
              </b>
            </span>
            <span>
              {t('roan.poolOnline', 'Online terminals')}{' '}
              <b className="ml-1 font-semibold tabular-nums text-foreground">
                {number.format(view.online)} / {number.format(view.terminals.length)}
              </b>
            </span>
          </>
        )}
        <Button
          type="button"
          className="ml-auto"
          size="xs"
          variant="outline"
          disabled={loading}
          onClick={() => void refresh()}
        >
          <RefreshCw className="size-3" />
          {loading ? t('roan.refreshing', 'Refreshing…') : t('roan.refresh', 'Refresh')}
        </Button>
      </div>
      {error && (
        <div role="alert" className="text-xs text-destructive">
          {t(
            'roan.poolReadError',
            'Couldn’t load the compute pool. Check your connection and refresh.'
          )}
        </div>
      )}
      {data && <RoanPoolSummary view={view} channels={data.summary?.api_channels} admin={admin} />}
    </div>
  )
}
