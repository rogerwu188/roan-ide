// Remember failures only for this session so restarting retries once.
export type RoandUpdateFailureHost = { kind: 'ssh' | 'wsl'; id: string }

export type RoandUpdateFailure = { code: string; reason: string }

const failedThisLaunch = new Map<string, RoandUpdateFailure>()

function key(host: RoandUpdateFailureHost): string {
  return `${host.kind}:${host.id}`
}

export function recordRoandUpdateFailedThisLaunch(
  host: RoandUpdateFailureHost,
  failure: RoandUpdateFailure
): void {
  failedThisLaunch.set(key(host), failure)
}

export function roandUpdateFailureThisLaunch(
  host: RoandUpdateFailureHost
): RoandUpdateFailure | null {
  return failedThisLaunch.get(key(host)) ?? null
}

export function roandUpdateFailedThisLaunch(host: RoandUpdateFailureHost): boolean {
  return failedThisLaunch.has(key(host))
}

export function clearRoandUpdateFailedThisLaunch(host: RoandUpdateFailureHost): void {
  failedThisLaunch.delete(key(host))
}
