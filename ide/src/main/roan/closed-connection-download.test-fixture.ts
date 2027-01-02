import { createHash } from 'node:crypto'
import { mkdtemp, open, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'
import { installFetchDispatcher } from '../network/fetch-dispatcher'
import { receiveFile } from './roan-range-download'

// Runs under Electron's own Node: its bundled undici differs from the one running the tests.
installFetchDispatcher()

const [url, size, sha256, mode] = process.argv.slice(2) as [string, string, string, string]
const source = { url, size: Number(size), sha256 }

async function slowReader() {
  const bytes = Buffer.alloc(source.size)
  await receiveFile(source, async (offset, chunk) => {
    await sleep(5)
    bytes.set(chunk, offset)
  })
  return bytes
}

async function slowDisk() {
  const directory = await mkdtemp(join(tmpdir(), 'roan-closed-download-'))
  const path = join(directory, 'part')
  const file = await open(path, 'wx+')
  try {
    await receiveFile(source, async (offset, chunk) => {
      await sleep(10)
      await file.write(chunk, 0, chunk.length, offset)
      await file.datasync()
    })
    return await readFile(path)
  } finally {
    await file.close()
    await rm(directory, { recursive: true })
  }
}

async function cancelled() {
  const controller = new AbortController()
  let received = 0
  const outcome = await receiveFile(
    { ...source, signal: controller.signal },
    async (_offset, chunk) => {
      await sleep(5)
      received += chunk.length
      if (received >= source.size / 2) {
        controller.abort()
      }
    }
  ).then(
    () => 'finished',
    () => 'cancelled'
  )
  // The crash arrived from a socket event, after the caller had already moved on.
  await sleep(300)
  return outcome
}

const result =
  mode === 'cancel'
    ? await cancelled()
    : createHash('sha256')
        .update(await (mode === 'disk' ? slowDisk() : slowReader()))
        .digest('hex')
process.stdout.write(result)
