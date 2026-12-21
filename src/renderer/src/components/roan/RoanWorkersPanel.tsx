import React, { useCallback, useEffect, useState } from 'react'
import { pollRoan } from './roan-poll'
import { Button } from '@/components/ui/button'
import type { RoanWorker } from '../../../../shared/roan/types'
import { RoanExecutorBadges, RoanPoolSummary } from './RoanPoolSummary'

/** 算力池：只读视图，读取 /v1/workers。 */
export function RoanWorkersPanel({ compact = false }: { compact?: boolean }): React.JSX.Element {
  const [workers, setWorkers] = useState<RoanWorker[]>([])
  const [diskFreeMb, setDiskFreeMb] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  const refresh = useCallback(async () => {
    setLoading(true)
    try {
      const res = await window.api.roan.listWorkers()
      if (res.ok) {
        setWorkers(res.workers ?? [])
        setDiskFreeMb(res.server?.disk_free_mb ?? null)
        setError(null)
      } else {
        setError(res.errorMsg || res.errorCode || '读取算力池失败')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
    setLoading(false)
  }, [])

  useEffect(() => pollRoan(refresh, 10000), [refresh])

  const online = workers.filter((w) => w.status === 'online').length

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-0 flex-1">
          <div className="text-xs font-semibold text-foreground">
            算力池（只读）
            <span className="ml-2 font-normal text-muted-foreground">
              在线 {online} / 共 {workers.length} 个 worker
              {diskFreeMb != null ? ` · 调度中心磁盘剩余 ${Math.round(diskFreeMb)} MB` : ''}
            </span>
          </div>
          <div className="text-[11px] text-muted-foreground">
            数据来自调度中心 /v1/workers，本视图只读，不能修改机器状态。
          </div>
        </div>
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={loading}
          onClick={() => void refresh()}
        >
          {loading ? '刷新中…' : '刷新'}
        </Button>
      </div>

      {error ? <div className="text-xs text-destructive">{error}</div> : null}

      {workers.length > 0 ? <RoanPoolSummary workers={workers} /> : null}

      {workers.length === 0 && !error ? (
        <div className="rounded-lg border border-border px-4 py-8 text-center text-xs text-muted-foreground">
          暂无算力节点
        </div>
      ) : null}

      <div className={`min-h-0 flex-1 overflow-auto ${compact ? '' : ''}`}>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
          {workers.map((w) => {
            const statusTone =
              w.status === 'online'
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400'
                : w.status === 'revoked'
                  ? 'bg-destructive/15 text-destructive'
                  : 'bg-muted text-muted-foreground'
            const running = w.running ?? w.slot_running ?? 0
            const total = w.slot_total ?? w.slots?.reduce((n, s) => n + (s.slots ?? 0), 0) ?? 0
            return (
              <div key={w.id} className="flex min-w-0 flex-col gap-2 rounded-lg border border-border p-3">
                <div className="flex items-center gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-xs font-semibold text-foreground">
                      {w.worker_label || w.name || w.id}
                    </div>
                    <div className="truncate font-mono text-[11px] text-muted-foreground">
                      {w.host || w.id}
                    </div>
                  </div>
                  <span
                    className={`rounded-full px-1.5 py-0.5 text-[10px] font-medium ${statusTone}`}
                  >
                    {w.status === 'online' ? '在线' : w.status === 'revoked' ? '已吊销' : '离线'}
                  </span>
                </div>
                <div className="flex flex-wrap gap-1">
                  {(w.adapters ?? []).map((a) => (
                    <span
                      key={a}
                      className="rounded border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground"
                    >
                      {a}
                    </span>
                  ))}
                  {w.no_usable_executor ? (
                    <span className="rounded border border-destructive/40 px-1.5 py-0.5 text-[10px] text-destructive">
                      无可用执行器
                    </span>
                  ) : null}
                </div>
                <RoanExecutorBadges worker={w} />
                <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
                  <div>
                    槽位：
                    <span className="text-foreground">
                      {running}/{total}
                    </span>
                  </div>
                  <div>
                    心跳：
                    <span className="text-foreground">
                      {w.heartbeat_age_s != null ? `${w.heartbeat_age_s}s 前` : '—'}
                    </span>
                  </div>
                </div>
                {w.slots && w.slots.length > 0 ? (
                  <div className="space-y-1">
                    {w.slots.map((s) => (
                      <div key={s.adapter} className="flex items-center gap-2 text-[11px]">
                        <span className="w-24 shrink-0 truncate text-muted-foreground">
                          {s.adapter}
                        </span>
                        <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
                          <div
                            className="h-full rounded-full bg-primary"
                            style={{
                              width: `${s.slots > 0 ? Math.min(100, Math.round((s.running / s.slots) * 100)) : 0}%`
                            }}
                          />
                        </div>
                        <span className="shrink-0 text-muted-foreground">
                          {s.running}/{s.slots}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
                {w.running_tasks && w.running_tasks.length > 0 ? (
                  <div className="space-y-0.5 text-[11px]">
                    <div className="text-muted-foreground">运行中任务</div>
                    {w.running_tasks.map((t) => (
                      <div key={t.id} className="truncate font-mono text-foreground">
                        {t.title || t.id}
                      </div>
                    ))}
                  </div>
                ) : null}
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}
