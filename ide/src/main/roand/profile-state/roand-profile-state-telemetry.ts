import type { RoandProfileStateAuthoritySelection } from '../../../shared/remote-runtime/roand-distribution/roand-health-types'

/** Exclude paths, profile IDs and serialized state from fleet telemetry. */
export type { RoandProfileStateAuthoritySelection }

type RoandProfileStateTelemetrySink = (line: string) => void

export function formatRoandProfileStateAuthoritySelected(
  selection: RoandProfileStateAuthoritySelection
): string {
  // Select fields explicitly so structural typing cannot leak extra runtime data.
  return `[roand-telemetry] ${JSON.stringify({
    event: 'profile_state_authority_selected',
    backend: selection.backend,
    classification: selection.classification,
    authority_mode: selection.authority_mode,
    runtime: selection.runtime,
    migrated: selection.migrated
  })}`
}

/** Use stderr without desktop dependencies; telemetry failures must not block serving. */
export function emitRoandProfileStateAuthoritySelected(
  selection: RoandProfileStateAuthoritySelection,
  sink: RoandProfileStateTelemetrySink = (line) => console.error(line)
): void {
  try {
    sink(formatRoandProfileStateAuthoritySelected(selection))
  } catch {}
}
