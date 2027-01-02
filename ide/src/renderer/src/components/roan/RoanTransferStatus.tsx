import { useEffect, useState } from 'react'
import { toast } from 'sonner'
import { Progress } from '@/components/ui/progress'
import { useTranslate } from '@/i18n/use-translate'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import type { RoanTransferProgress } from '../../../../shared/roan/types'
import { formatBytes } from '../../../../shared/text/format-bytes'
import { duration } from './task-progress'

const CONFIRMED_MS = 1000

function Summary({ rows }: { rows: RoanTransferProgress[] }) {
  const t = useTranslate()
  const bytes = rows.reduce((sum, row) => sum + row.bytes, 0)
  const total = rows.every((row) => row.total != null)
    ? rows.reduce((sum, row) => sum + (row.total ?? 0), 0)
    : 0
  const speed = rows.reduce((sum, row) => sum + row.speed, 0)
  const offline = rows.some((row) => row.offline)
  // Sent bytes are not a finished upload until the server confirms it.
  const complete = rows[0].upload ? rows.every((row) => row.confirmed) : !offline && bytes >= total
  const fraction = total ? Math.min(complete ? 1 : 0.99, bytes / total) : 0
  const percent = uiNumberFormat({ style: 'percent', maximumFractionDigits: 0 }).format(fraction)
  const label = rows[0].upload
    ? t('roan.transferUploading', 'Uploading files')
    : t('roan.transferDownloading', 'Downloading files')
  return (
    <div className="space-y-1.5 text-xs tabular-nums">
      <div className="flex items-center justify-between gap-3 font-medium">
        <span>{label}</span>
        {!!total && <span>{percent}</span>}
      </div>
      {!!total && <Progress value={fraction * 100} aria-label={label} className="h-1.5" />}
      <div className="flex flex-wrap gap-x-2 text-muted-foreground">
        <span>
          {formatBytes(bytes)}
          {total ? ` / ${formatBytes(total)}` : ''}
        </span>
        {!offline && speed > 0 && (
          <span>{t('roan.transferRate', '{{rate}}/s', { rate: formatBytes(speed) })}</span>
        )}
        {!offline && speed > 0 && total > bytes && (
          <span>
            {t('roan.transferTimeLeft', 'About {{time}} left', {
              time: duration(Math.ceil((total - bytes) / speed) * 1000, t)
            })}
          </span>
        )}
      </div>
      {offline && (
        <div className="text-status-warning-text">
          {t(
            'roan.transferOffline',
            'Network disconnected. Transfers will resume automatically when you reconnect.'
          )}
        </div>
      )}
    </div>
  )
}

export function RoanTransferStatus({ owner }: { owner?: string }) {
  const [rows, setRows] = useState<RoanTransferProgress[]>([])
  useEffect(() => {
    if (!owner) {
      return
    }
    const active = new Map<string, RoanTransferProgress>()
    let timer: number | undefined
    let confirmed: RoanTransferProgress | undefined
    let confirmedTimer: number | undefined
    const show = () => {
      const current = [...active.values()]
      setRows(confirmed ? [...current, confirmed] : current)
    }
    const off = window.api.roan.onTransferProgress?.((row) => {
      if (row.owner !== owner) {
        return
      }
      if (row.finished) {
        active.delete(row.id)
      } else {
        active.set(row.id, row)
      }
      if (row.upload) {
        // Hold the last confirmed upload briefly so its 100% is seen; a running upload replaces it.
        window.clearTimeout(confirmedTimer)
        const uploading = [...active.values()].some((other) => other.upload)
        confirmed = row.finished && row.confirmed && !uploading ? row : undefined
        if (confirmed) {
          confirmedTimer = window.setTimeout(() => {
            confirmed = undefined
            show()
          }, CONFIRMED_MS)
        }
      }
      timer ??= window.setTimeout(() => {
        timer = undefined
        show()
      }, 150)
    })
    return () => {
      window.clearTimeout(timer)
      window.clearTimeout(confirmedTimer)
      off?.()
    }
  }, [owner])
  useEffect(() => {
    const id = 'roan-task:transfers'
    if (!rows.length) {
      toast.dismiss(id)
      return
    }
    const uploads = rows.filter((row) => row.upload)
    const downloads = rows.filter((row) => !row.upload)
    toast.loading(
      <div className="space-y-2">
        {uploads.length > 0 && <Summary rows={uploads} />}
        {downloads.length > 0 && <Summary rows={downloads} />}
      </div>,
      { id, duration: Infinity }
    )
  }, [rows])
  useEffect(
    () => () => {
      toast.dismiss('roan-task:transfers')
    },
    []
  )
  return null
}
