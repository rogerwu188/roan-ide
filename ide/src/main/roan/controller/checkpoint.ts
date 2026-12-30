import { readFile, rename, rm, writeFile } from 'node:fs/promises'

let pending = Promise.resolve()

/** A handover or account reset must take effect after every earlier snapshot. */
export function saveControllerCheckpoint(file: string, encrypted: Buffer | null): void {
  pending = pending
    .then(async () => {
      const temporary = `${file}.new`
      if (!encrypted) {
        await rm(file, { force: true })
        await rm(temporary, { force: true })
        return
      }
      await writeFile(temporary, encrypted, { mode: 0o600 })
      await rename(temporary, file)
    })
    .catch(() => {
      // Keep the last complete checkpoint if storage is unavailable.
    })
}

export function flushControllerCheckpoint(): Promise<void> {
  return pending
}

export async function readControllerCheckpoint(file: string): Promise<Buffer | null> {
  await pending
  try {
    return await readFile(file)
  } catch (error) {
    if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
      return null
    }
    throw error
  }
}
