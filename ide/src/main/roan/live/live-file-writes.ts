export type LiveFileWrite = {
  selected: string
  root: string
  path: string
  created: boolean
  directories: string[]
}

// The same worktree code also runs in the plain Node channel, without desktop IPC.
let listener: ((write: LiveFileWrite) => void) | undefined

export function onLiveFileWrite(callback: (write: LiveFileWrite) => void): void {
  listener = callback
}

export function publishLiveFileWrite(write: LiveFileWrite): void {
  try {
    listener?.(write)
  } catch (error) {
    // A renderer closing after the rename must never cause a second edit.
    console.warn('[live] Cannot deliver file change', error)
  }
}
