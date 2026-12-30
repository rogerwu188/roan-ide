import { roanSessionAddressSql } from '../roan-session-address-sql'
import type { RoanSessionId } from '../../../../../shared/agent-session/identity/roan-session-address'
import type { RunRow } from '../orchestration-records'

type RunCoordinatorRoanSessionFields = Pick<
  RunRow,
  'coordinator_roan_session_id' | 'coordinator_roan_session_id_generation' | 'consumer_generation'
>

/** Count a coordinator session id only at its stamped consumer generation; older writers bump generation without clearing it. */
export function currentRunCoordinatorRoanSessionId(
  run: RunCoordinatorRoanSessionFields
): RoanSessionId | null {
  return run.coordinator_roan_session_id_generation === run.consumer_generation
    ? run.coordinator_roan_session_id
    : null
}

/** The same rule in SQL, for a `runs` row named `row` (a table name, alias, or `NEW`). */
export function currentRunCoordinatorRoanSessionIdSql(row: string): string {
  return `(CASE WHEN ${row}.coordinator_roan_session_id_generation = ${row}.consumer_generation
    THEN ${row}.coordinator_roan_session_id END)`
}

/** The coordinator's `roan_session_id:<id>` address in SQL; NULL when it has no current ROAN IDE session id. */
export function currentRunCoordinatorSessionAddressSql(row: string): string {
  return roanSessionAddressSql(currentRunCoordinatorRoanSessionIdSql(row))
}
