import { AsyncLocalStorage } from 'node:async_hooks'
import { randomUUID } from 'node:crypto'
import type { WebContents } from 'electron'
import type { RoanTransferProgress } from '../../shared/roan/transfer-types'

type Report = (bytes?: number, total?: number, offline?: boolean, upload?: boolean) => void
type Transfer = { report: Report; confirm: () => void }
const transfers = new AsyncLocalStorage<Transfer>()

export function transferProgress(upload: boolean) {
  const report = transfers.getStore()?.report
  if (!report) {
    return
  }
  return (bytes: number, total?: number, offline = false) => report(bytes, total, offline, upload)
}

export function transferOffline() {
  transfers.getStore()?.report(undefined, undefined, true)
}

/** The server accepted the upload; until then sent bytes are not shown as complete. */
export function transferConfirmed() {
  transfers.getStore()?.confirm()
}

// Only the initiating window gets numeric progress. No file paths, credentials or signed URLs.
export async function trackTransfer<T>(
  sender: WebContents,
  owner: string,
  upload: boolean,
  run: () => Promise<T>
): Promise<T> {
  const event: RoanTransferProgress = {
    id: randomUUID(),
    owner,
    upload,
    bytes: 0,
    speed: 0,
    offline: false,
    finished: false
  }
  let last = 0
  let sampleTime = 0
  let sampleBytes = 0
  function emit() {
    if (typeof owner !== 'string' || !owner || !sender?.send || sender.isDestroyed()) {
      return
    }
    try {
      sender.send('roan:transferProgress', event)
    } catch {
      // The initiating frame can disappear between the check and the send.
    }
  }
  const report: Report = (
    bytes = event.bytes,
    total,
    offline = false,
    uploading = event.upload
  ) => {
    if (event.finished) {
      return
    }
    const now = performance.now()
    const changed = offline !== event.offline || event.upload !== uploading || bytes < event.bytes
    if (changed || !sampleTime) {
      sampleBytes = bytes
      sampleTime = now
      event.speed = 0
    }
    if (total !== undefined || event.upload !== uploading) {
      event.total = total
    }
    event.upload = uploading
    event.bytes = bytes
    event.offline = offline
    if (!changed && last && now - last < 250 && bytes !== event.total) {
      return
    }
    if (now - sampleTime >= 400 && !offline) {
      const speed = (Math.max(0, bytes - sampleBytes) * 1000) / (now - sampleTime)
      event.speed = event.speed ? 0.6 * event.speed + 0.4 * speed : speed
      sampleTime = now
      sampleBytes = bytes
    }
    last = now
    emit()
  }
  const confirm = () => {
    event.confirmed = true
    event.offline = false
  }
  try {
    return await transfers.run({ report, confirm }, run)
  } finally {
    if (last) {
      event.finished = true
      emit()
    }
  }
}
