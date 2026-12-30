import { ROAN_GITHUB_URL } from '../../../../shared/github/repositories/roan-repo'
import type { RoanStarState } from './use-roan-star-state'

export function openRoanGitHub(): Promise<void> {
  return window.api.shell.openUrl(ROAN_GITHUB_URL)
}

export async function handleRoanStarClick(
  source: 'landing' | 'settings',
  state: RoanStarState,
  setState: (next: RoanStarState) => void
): Promise<void> {
  if (state === 'web-fallback') {
    await openRoanGitHub()
    return
  }
  if (state !== 'not-starred') {
    return
  }

  setState('starring')
  let ok = false
  try {
    ok = await window.api.gh.starRoan(source)
  } catch {
    // IPC can fail before the main process reports a result.
  }
  if (ok !== true) {
    setState('web-fallback')
    return
  }
  setState('starred')
  await window.api.starNag.complete()
}
