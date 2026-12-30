import { createRequire } from 'node:module'
import { resolve } from 'node:path'
import { spawnWorkerThread } from '../../../worker-threads/worker-thread-spawn'
import type * as RoanJournalWorker from './session-scanner-roan-journal-worker'

let client: RoanJournalWorker.RoanJournalSqliteWorkerClient | null = null

/** Mock factory body: route the journal worker API to a real reader thread running the source entry. */
export function realRoanJournalWorker(actual: typeof RoanJournalWorker): typeof RoanJournalWorker {
  const require = createRequire(import.meta.url)
  const loader = require.resolve('tsx/cjs')
  const entry = resolve('src/main/foreign-sqlite-readers/foreign-sqlite-reader-entry.ts')
  const current = () => {
    client ??= new actual.RoanJournalSqliteWorkerClient({
      workerFactory: () =>
        spawnWorkerThread(`require(${JSON.stringify(loader)}); require(${JSON.stringify(entry)})`, {
          name: 'roan-foreign-sqlite-reader',
          eval: true,
          execArgv: ['--conditions=roan-source']
        })
    })
    return client
  }
  return {
    ...actual,
    getRoanJournalSqliteClient: async () => current(),
    discoverRoanJournalRowsViaWorker: (args) => current().discover(args),
    parseRoanJournalSessionViaWorker: (args) => current().parse(args),
    captureRoanJournalSessionViaWorker: (args) => current().capture(args)
  }
}

export function disposeRealRoanJournalWorker(): void {
  client?.dispose()
  client = null
}
