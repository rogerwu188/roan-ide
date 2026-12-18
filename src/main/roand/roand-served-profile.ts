// The ROAN IDE profile this roand opened at startup, which it serves for the process's life.

let served: string | null = null

export function recordRoandServedProfile(profileId: string): void {
  served = profileId
}

/** Null before a profile opens: nothing is served yet. */
export function roandServedProfileId(): string | null {
  return served
}
