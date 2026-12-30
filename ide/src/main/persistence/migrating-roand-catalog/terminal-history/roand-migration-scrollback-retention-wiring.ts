import type { Store } from '../../loading-store/store'
import {
  listRoandMigrationSourceCutovers,
  setRoandMigrationJournalChangeListener
} from '../cutover-journals/roand-migration-cutover-journal'

export function installRoandMigrationScrollbackRetention(
  userDataPath: string,
  store: Pick<Store, 'syncRoandMigrationScrollbackRetention'>
): void {
  const sync = (path: string): void => {
    try {
      // Retain bytes until durable commit/abort; closed tabs must still upload on retry.
      const pending = listRoandMigrationSourceCutovers(path).filter(
        (cutover) => cutover.phase === 'source-fenced' || cutover.phase === 'destination-staged'
      )
      store.syncRoandMigrationScrollbackRetention(pending.map((cutover) => cutover.manifest))
    } catch (error) {
      // An unreadable journal keeps whatever is held; releasing on a guess could lose bytes.
      console.warn('[roand-migration] Could not sync scrollback retention:', error)
    }
  }
  setRoandMigrationJournalChangeListener(sync)
  sync(userDataPath)
}
