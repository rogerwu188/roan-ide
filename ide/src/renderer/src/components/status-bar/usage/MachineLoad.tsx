import { useEffect, useState } from 'react'
import type { HostMemory } from '../../../../../shared/diagnostics/process-stats-types'
import { callRuntimeRpc } from '@/runtime/rpc/calls/runtime-rpc-call'
import { useTranslate } from '@/i18n/use-translate'
import { formatMemoryCompact } from '../resources/popover/resource-usage-metrics'
import { readRuntimeHostResources } from '../host-connections/runtime-host-resources'

export function MachineLoad({ environmentId }: { environmentId: string | null }) {
  const t = useTranslate()
  const [sample, setSample] = useState<HostMemory | null | undefined>(undefined)
  useEffect(() => {
    let closed = false
    let timer: number | undefined
    const poll = async () => {
      let host: HostMemory | null = null
      try {
        if (environmentId === null) {
          host = (await window.api.memory.getSnapshot())?.host ?? null
        } else {
          const result = await readRuntimeHostResources(
            environmentId,
            (id) =>
              callRuntimeRpc<unknown>(
                { kind: 'environment', environmentId: id },
                'diagnostics.memory',
                { includeAgents: false },
                { timeoutMs: 5000 }
              ),
            () => !closed
          )
          if (result?.status === 'sampled') {
            host = result.snapshot.host
          }
        }
      } catch {
        host = null
      }
      if (closed) {
        return
      }
      setSample(host)
      timer = window.setTimeout(() => void poll(), 5000)
    }
    void poll()
    return () => {
      closed = true
      window.clearTimeout(timer)
    }
  }, [environmentId])
  return (
    <span className="block whitespace-normal text-[11px] font-normal text-muted-foreground tabular-nums">
      {sample === undefined ? (
        '…'
      ) : !sample ? (
        '—'
      ) : (
        <>
          {Number.isFinite(sample.loadAverage1m) && sample.cpuCoreCount > 0 && (
            <>
              {t('desktopLoad.load', 'Load (1 min)')} {sample.loadAverage1m.toFixed(2)} /{' '}
              {sample.cpuCoreCount} ·{' '}
            </>
          )}
          {Number.isFinite(sample.usedMemory) && sample.totalMemory > 0 ? (
            <>
              {formatMemoryCompact(sample.usedMemory)} / {formatMemoryCompact(sample.totalMemory)}
            </>
          ) : (
            '—'
          )}
        </>
      )}
    </span>
  )
}
