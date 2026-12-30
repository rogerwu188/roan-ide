import { mkdtemp, readdir, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { expect, it } from 'vitest'
import {
  flushControllerCheckpoint,
  readControllerCheckpoint,
  saveControllerCheckpoint
} from './checkpoint'

it('cannot restore a stale controller after handing over while a save is pending', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'roan-controller-'))
  try {
    const file = join(dir, 'session.bin')
    expect(await readControllerCheckpoint(file)).toBeNull()
    saveControllerCheckpoint(file, Buffer.from('first'))
    saveControllerCheckpoint(file, Buffer.from('second'))
    expect(await readControllerCheckpoint(file)).toEqual(Buffer.from('second'))
    saveControllerCheckpoint(file, Buffer.from('pending'))
    saveControllerCheckpoint(file, null)
    await flushControllerCheckpoint()
    expect(await readControllerCheckpoint(file)).toBeNull()
    expect(await readdir(dir)).toEqual([])
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})
