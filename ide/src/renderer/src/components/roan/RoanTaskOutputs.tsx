import { useState } from 'react'
import { usePendingDownloads, downloadChanged } from './use-pending-downloads'
import { parseRoanTimestamp } from '../../../../shared/roan/utc-time'
import { useTranslate, useIntlLocale } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import type {
  RoanPendingDownload,
  RoanTaskDetail,
  RoanTaskOutput,
  RoanOutputsNote
} from '../../../../shared/roan/types'
import { authorized } from './roan-chat-scope'
import type { Scope } from './project-chat'
import { useExpired, useRunClock } from './run-clock'
import { uiNumberFormat } from '@/i18n/ui-intl-formatters'
import { formatBytes } from '../../../../shared/text/format-bytes'
import { outputGroups } from '../../../../shared/roan/task-outputs'
import { previewableOutputMime } from '../../../../shared/roan/output-image'
import { RoanOutputImage } from './RoanOutputImage'
import { uploadPercent } from './task-progress'
import { AlertTriangle, CheckCircle2, Download, FileText, FolderOpen } from 'lucide-react'

type SaveState = {
  saving?: boolean
  saved?: boolean
  failed?: boolean
  token?: string
  errorCode?: string
}

function Output({
  batch,
  state,
  save,
  cancel,
  record,
  reset,
  scope,
  taskId,
  file,
  percent
}: {
  scope: Scope
  taskId: string
  file: RoanTaskOutput
  percent?: string
  batch: boolean
  state: SaveState
  save: () => Promise<void>
  cancel: () => Promise<void>
  record?: RoanPendingDownload
  reset: () => void
}) {
  const t = useTranslate()
  const api = window.api.roan
  const { token = '', saving, failed, saved } = state
  const expired = useExpired(file.expires_at) || ['expired', 'deleted'].includes(file.status ?? '')
  const stale =
    state.errorCode === 'DOWNLOAD_CHANGED' || downloadChanged(file, record) || (record && expired)
  const uploading =
    ['uploading', 'pending', 'processing'].includes(file.status ?? '') && !file.storage_error
  const ready = !expired && file.status === 'ready' && !file.storage_error && !!file.id
  const name = (typeof file.name === 'string' && file.name) || t('roan.artifacts', 'Artifacts')
  const icon = <FileText className="size-4 shrink-0 text-muted-foreground" />
  async function reveal() {
    if (!authorized(scope, true) || !api.revealChatOutput) {
      return
    }
    const ok = await api.revealChatOutput(token).catch(() => false)
    if (!ok) {
      reset()
    }
  }
  return (
    <li className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 py-1.5">
      <span className="flex min-w-0 flex-[1_1_9rem] items-center gap-2 [overflow-wrap:anywhere]">
        {ready &&
        file.id &&
        api.previewChatOutput &&
        authorized(scope, true) &&
        previewableOutputMime(file) ? (
          <RoanOutputImage
            key={JSON.stringify([scope.expectedOwner, scope.project, taskId])}
            scope={scope}
            taskId={taskId}
            id={file.id}
            name={name}
            fallback={icon}
          />
        ) : (
          icon
        )}
        <bdi>{name}</bdi>
      </span>
      {typeof file.size === 'number' && (
        <span className="tabular-nums text-muted-foreground">{formatBytes(file.size)}</span>
      )}
      {saved && token && api.revealChatOutput ? (
        <Button size="xs" variant="outline" onClick={() => void reveal()}>
          <FolderOpen className="size-3.5" />
          {t('roan.runReveal', 'Show in folder')}
        </Button>
      ) : saved ? (
        <span role="status">{t('roan.saved', 'Saved')}</span>
      ) : !ready ? (
        <span
          className={uploading || expired ? 'text-muted-foreground' : 'text-status-warning-text'}
        >
          {expired
            ? t('roan.runExpired', 'Expired')
            : uploading
              ? percent
                ? t('roan.uploadProgress', 'Uploading · {{percent}}', { percent })
                : t('roan.uploading', 'Uploading…')
              : file.storage_error ||
                  ['failed', 'error', 'upload_failed'].includes(file.status ?? '')
                ? t('roan.runUploadFailed', 'Upload failed')
                : t('roan.notUploaded', 'Not uploaded')}
        </span>
      ) : !api.saveChatOutput ? (
        <span>
          {t(
            'roan.downloadsArentSupportedInThisVersion',
            'Downloads aren’t supported in this version'
          )}
        </span>
      ) : (
        <Button
          size="xs"
          variant="outline"
          disabled={batch || saving || !authorized(scope, true)}
          onClick={() => void save()}
        >
          <Download className="size-3.5" />
          {saving
            ? t('roan.runDownloadBusy', 'Downloading…')
            : stale
              ? t('roan.downloadAgain', 'Download again')
              : record
                ? t('roan.resumeDownload', 'Resume download')
                : t('roan.download', 'Download')}
        </Button>
      )}
      {!saved && (record || saving) && api.cancelChatDownload && (
        <Button
          size="xs"
          variant="ghost"
          disabled={!authorized(scope, true)}
          onClick={() => void cancel()}
        >
          {t('roan.cancelDownload', 'Cancel download')}
        </Button>
      )}
      {!saved && !saving && (failed || stale) && (
        <span role="status" className="w-full text-destructive">
          {stale
            ? t('roan.downloadChanged', 'The file changed or expired. Download it again.')
            : state.errorCode === 'DISK_FULL'
              ? t('roan.downloadDiskFull', 'Free up disk space and try again.')
              : t('roan.runDownloadFailed', 'Download failed. Try again.')}
        </span>
      )}
    </li>
  )
}

function itemCount(value: number | unknown[]): number {
  return Array.isArray(value) ? value.length : Number.isSafeInteger(value) && value > 0 ? value : 0
}

function OutputNote({ note }: { note: RoanOutputsNote }) {
  const t = useTranslate()
  const locale = useIntlLocale()
  const missing = itemCount(note.not_uploaded)
  const packed = itemCount(note.packed)
  const warning = missing > 0 || (packed > 0 && note.archive_uploaded === false)
  const fmt = uiNumberFormat()
  const text =
    (locale.startsWith('zh') && note.text) ||
    [
      packed &&
        t('roan.runPackedCount', 'Files in archive · {{total}}', { total: fmt.format(packed) }),
      packed && note.archive_uploaded === false && t('roan.runUploadFailed', 'Upload failed'),
      missing &&
        t('roan.runMissingCount', 'Files not uploaded · {{total}}', { total: fmt.format(missing) })
    ]
      .filter(Boolean)
      .join('\n')
  if (!text) {
    return null
  }
  return (
    <div
      className={
        warning
          ? 'flex items-start gap-2 rounded-md bg-status-warning-background px-3 py-2 text-status-warning-foreground'
          : 'text-muted-foreground'
      }
    >
      {warning && <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />}
      <span className="whitespace-pre-wrap">{text}</span>
    </div>
  )
}

function FileList({
  downloads,
  scope,
  taskId,
  files,
  upload,
  title
}: {
  scope: Scope
  taskId: string
  downloads: ReturnType<typeof usePendingDownloads>
  files: RoanTaskOutput[]
  upload?: RoanTaskDetail['finishing']
  title?: string
}) {
  const t = useTranslate()
  const [states, setStates] = useState<Record<string, SaveState>>({})
  const [batch, setBatch] = useState(false)
  function update(id: string, state: SaveState) {
    setStates((current) => ({ ...current, [id]: state }))
  }
  const recordFor = (file: RoanTaskOutput) => downloads.rows.find((row) => row.id === file.id)
  async function cancel(id: string) {
    if (!authorized(scope, true)) {
      return
    }
    try {
      await window.api.roan.cancelChatDownload?.({ ...scope, taskId, id })
      if (!states[id]?.saving) {
        update(id, {})
        downloads.refresh()
      }
    } catch {
      update(id, { failed: true })
    }
  }
  async function save(file: RoanTaskOutput) {
    const { id } = file
    const api = window.api.roan
    if (
      !id ||
      !api.saveChatOutput ||
      !authorized(scope, true) ||
      states[id]?.saving ||
      states[id]?.saved
    ) {
      return
    }
    update(id, { saving: true })
    try {
      if (downloadChanged(file, recordFor(file))) {
        await api.cancelChatDownload?.({ ...scope, taskId, id })
      }
      const res = await api.saveChatOutput({ ...scope, taskId, id })
      update(id, {
        saved: res.ok,
        token: res.revealToken,
        errorCode: res.errorCode,
        failed: !res.ok && res.errorCode !== 'CANCELLED'
      })
    } catch {
      update(id, { failed: true })
    } finally {
      downloads.refresh()
    }
  }
  const now = useRunClock(files.length > 1 && files.some((file) => !!file.expires_at))
  const available = files.filter(
    (file) =>
      file.id &&
      file.status === 'ready' &&
      !file.storage_error &&
      !(parseRoanTimestamp(file.expires_at) <= now)
  )
  const pending = available.filter((file) => !states[file.id!]?.saved)
  async function saveAll() {
    setBatch(true)
    try {
      for (let i = 0; i < pending.length; i += 8) {
        if (!authorized(scope, true)) {
          break
        }
        await Promise.all(pending.slice(i, i + 8).map(save))
      }
    } finally {
      setBatch(false)
    }
  }
  if (!files.length) {
    return null
  }
  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        {title && (
          <h3 className="font-medium">
            {title} · {uiNumberFormat().format(files.length)}
          </h3>
        )}
        {available.length > 1 && pending.length > 0 && window.api.roan.saveChatOutput && (
          <Button
            size="xs"
            variant="outline"
            disabled={
              batch || Object.values(states).some((s) => s.saving) || !authorized(scope, true)
            }
            onClick={() => void saveAll()}
          >
            <Download className="size-3.5" />
            {batch
              ? t('roan.transferBatch', 'Downloaded {{done}} of {{count}}', {
                  done: available.length - pending.length,
                  count: available.length
                })
              : t('roan.transferAll', 'Download all')}
          </Button>
        )}
      </div>
      <ul className="divide-y divide-border/60">
        {files.map((file, i) => (
          <Output
            key={file.id || i}
            scope={scope}
            taskId={taskId}
            file={file}
            state={states[file.id ?? ''] ?? {}}
            reset={() => update(file.id!, { failed: true })}
            save={() => save(file)}
            cancel={() => cancel(file.id!)}
            record={recordFor(file)}
            batch={batch}
            percent={upload?.file && upload.file === file.name ? uploadPercent(upload) : undefined}
          />
        ))}
      </ul>
    </>
  )
}

export function RoanTaskOutputs({ task, scope }: { task: RoanTaskDetail; scope: Scope }) {
  const t = useTranslate()
  const downloads = usePendingDownloads(scope, task.id)
  const { files, previous } = outputGroups(task)
  for (const record of downloads.rows) {
    if (
      !files.some((file) => file.id === record.id) &&
      !previous.some((group) => group.files.some((file) => file.id === record.id))
    ) {
      files.push({ ...record, status: 'expired' })
    }
  }
  const recovered = Boolean(task.recovery_message)
  if (!files.length && !previous.length && !recovered && !task.outputs_note) {
    return null
  }
  return (
    <section className="min-w-0 space-y-2 border-t border-border/70 pt-2.5 text-xs [overflow-wrap:anywhere]">
      {recovered && (
        <p className="flex items-center gap-2 font-medium">
          <CheckCircle2 className="size-4 shrink-0 text-status-success" />
          {t('roan.runRecovered', 'The previous run finished. Its results were recovered.')}
        </p>
      )}
      {previous.map(({ attempt, reply, files: earlierFiles }) => (
        <div key={attempt} className="space-y-2">
          {reply && (
            <details>
              <summary className="w-fit cursor-pointer font-medium">
                {t('roan.runPreviousReply', 'Previous reply')}
              </summary>
              <div className="mt-2 text-sm leading-relaxed whitespace-pre-wrap">{reply}</div>
            </details>
          )}
          <FileList
            key={JSON.stringify([scope.expectedOwner, scope.project, task.id])}
            scope={scope}
            taskId={task.id}
            downloads={downloads}
            files={earlierFiles}
            title={t('roan.runPreviousFiles', 'Files from the previous run')}
          />
        </div>
      ))}
      {task.outputs_note && <OutputNote note={task.outputs_note} />}
      <FileList
        key={JSON.stringify([scope.expectedOwner, scope.project, task.id])}
        scope={scope}
        taskId={task.id}
        downloads={downloads}
        files={files}
        upload={task.finishing?.stage === 'upload' ? task.finishing : undefined}
        title={recovered && !previous.length ? undefined : t('roan.artifacts', 'Artifacts')}
      />
    </section>
  )
}
