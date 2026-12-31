import { lstatSync, realpathSync } from 'node:fs'
import { join } from 'node:path'
import { getAppEnvironment, hasAppEnvironment } from '../../../shared/app-lifecycle/app-environment'
import {
  isRoanJournalSessionPath,
  splitRoanJournalSessionPath
} from '../../../shared/ai-vault/session-display/roan-journal-session-path'

// Only the desktop chooses old data roots. Never accept a SQLite path from a resume request.
export function orcaJournalPaths(): string[] {
  if (!hasAppEnvironment()) {
    return []
  }
  const appData = getAppEnvironment().getPath('appData')
  const paths = new Set<string>()
  for (const name of ['Orca', 'orca']) {
    const db = join(appData, name, 'agent-session-domain.db')
    try {
      if (lstatSync(join(appData, name)).isDirectory() && lstatSync(db).isFile()) {
        paths.add(realpathSync.native(db))
      }
    } catch {
      // A missing profile cannot suppress results from the remaining stores.
    }
  }
  return [...paths]
}

// Snapshot the roots once per list/search projection. Revalidate on the next request.
export function orcaJournalLookup() {
  let paths: string[] | undefined
  return (filePath: string) => {
    const source = splitRoanJournalSessionPath(filePath)
    return source && (paths ??= orcaJournalPaths()).includes(source.dbPath) ? source : null
  }
}

// Only a current-profile journal needs an existing chat owner. An Orca conversation
// acquires its first ROAN owner when the user opens it.
export function journalRequiresOwner() {
  const fromOrca = orcaJournalLookup()
  return (path?: string) => Boolean(path && isRoanJournalSessionPath(path) && !fromOrca(path))
}
