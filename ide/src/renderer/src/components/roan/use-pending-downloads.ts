import type { Translate } from '@/i18n/use-translate'
import { useEffect, useState } from 'react'
import type { RoanPendingDownload, RoanTaskOutput } from '../../../../shared/roan/types'
import type { Scope } from './project-chat'

export function usePendingDownloads({ expectedOwner, project }: Scope, taskId: string) {
  const [revision, setRevision] = useState(0)
  const [pending, setPending] = useState<{ key: string; rows: RoanPendingDownload[] }>()
  const key = JSON.stringify([expectedOwner, project, taskId])
  useEffect(() => {
    let current = true
    void window.api.roan
      .pendingChatDownloads?.({ expectedOwner, project, taskId })
      .then((rows) => {
        if (current) {
          setPending({ key, rows })
        }
      })
      .catch(() => undefined)
    return () => {
      current = false
    }
  }, [key, expectedOwner, project, taskId, revision])
  return {
    rows: pending?.key === key ? pending.rows : [],
    refresh: () => setRevision((value) => value + 1)
  }
}

export function downloadChanged(file: RoanTaskOutput, record?: RoanPendingDownload) {
  return (
    !!record &&
    ((file.size != null && file.size !== record.size) ||
      (!!file.sha256 && file.sha256 !== record.sha256))
  )
}

export function downloadError(t: Translate, code?: string) {
  switch (code) {
    case 'DISK_FULL':
      return t('roan.downloadDiskFull', 'There isn’t enough disk space to save the file.')
    case 'ROAN_ACCOUNT_CHANGED':
      return t(
        'roan.downloadAccountChanged',
        'Switch back to the original account to continue the download.'
      )
    case 'DOWNLOAD_MISMATCH':
      return t('roan.downloadMismatch', 'Download the file again because it failed verification.')
    default:
      return t('roan.runDownloadFailed', 'The download failed, so please try again.')
  }
}
