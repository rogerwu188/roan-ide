import { readFile, rm, stat, symlink, utimes, writeFile } from 'node:fs/promises'
import { basename, join } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { ROAND_MANAGED_ACTIVATION_ROOT_ENV } from '../../../shared/remote-runtime/serve-supervisor/roand-managed-launch-env'
import {
  consumeRoandStartupQualification,
  isQualifiableRoandSlot,
  roandStartupQualificationKey,
  roandStartupQualificationUnchangedBy,
  recordRoandStartupQualification
} from './roand-startup-qualification'
import { createQualifiableRoandSlot } from './testing/qualifiable-roand-slot-fixture'

const cleanups: (() => Promise<void>)[] = []
afterEach(async () => {
  await Promise.all(cleanups.splice(0).map((cleanup) => cleanup()))
})

/** Same length and same mtime: only the inode change time tells the files apart. */
async function rewriteInPlace(path: string): Promise<void> {
  const before = await stat(path)
  const text = await readFile(path, 'utf8')
  await writeFile(path, text.replace(/^\/\//, '/*').replace(/\n$/, '*'))
  await utimes(path, before.atime, before.mtime)
}

describe('startup qualification of a standalone slot', () => {
  it('admits only a slot directly under the serving profile, or a managed one', async () => {
    const { userDataPath, slotDir } = await createQualifiableRoandSlot()
    const profile = { ROAN_USER_DATA: userDataPath }

    expect(await isQualifiableRoandSlot(slotDir, profile, undefined)).toBe(true)
    expect(
      await isQualifiableRoandSlot(
        slotDir,
        { ROAN_USER_DATA: join(userDataPath, 'other') },
        undefined
      )
    ).toBe(false)
    expect(
      await isQualifiableRoandSlot(
        join(userDataPath, '.roan-remote', 'runtimes'),
        profile,
        undefined
      )
    ).toBe(false)
    expect(await isQualifiableRoandSlot('/opt/roan-server/roand', profile, undefined)).toBe(false)

    // A data root configured through a link owns the same slots, whichever spelling the slot has.
    const alias = `${userDataPath}-alias`
    await symlink(userDataPath, alias)
    cleanups.push(() => rm(alias, { force: true }))
    const aliased = { ROAN_USER_DATA: alias }
    expect(await isQualifiableRoandSlot(slotDir, aliased, undefined)).toBe(true)
    expect(
      await isQualifiableRoandSlot(
        join(alias, '.roan-remote', basename(slotDir)),
        profile,
        undefined
      )
    ).toBe(true)
    expect(await isQualifiableRoandSlot('/opt/roan-server/roand', aliased, undefined)).toBe(false)
    expect(
      await isQualifiableRoandSlot(
        '/opt/roan-server/roand',
        { [ROAND_MANAGED_ACTIVATION_ROOT_ENV]: '/x' },
        undefined
      )
    ).toBe(true)
  })

  it('vouches once for a slot the full check left untouched', async () => {
    const { slotDir, version } = await createQualifiableRoandSlot()

    const { key } = await roandStartupQualificationUnchangedBy(
      slotDir,
      version,
      async () => 'checked'
    )
    expect(key).not.toBeNull()
    await recordRoandStartupQualification(slotDir, key!)

    const atLaunch = await roandStartupQualificationKey(slotDir, version)
    expect(await consumeRoandStartupQualification(slotDir, atLaunch)).toBe(true)
    expect(await consumeRoandStartupQualification(slotDir, atLaunch)).toBe(false)
  })

  it('does not vouch when a file changed while the full check ran', async () => {
    const { slotDir, version, artifacts } = await createQualifiableRoandSlot()

    const { key } = await roandStartupQualificationUnchangedBy(slotDir, version, () =>
      rewriteInPlace(join(slotDir, artifacts[0]))
    )

    expect(key).toBeNull()
  })

  it.each(['artifact', 'runtime', 'environment'] as const)(
    'requires the full check again after the %s changes',
    async (changed) => {
      const { slotDir, version, artifacts, userDataPath } = await createQualifiableRoandSlot()
      const runtime = join(userDataPath, 'node')
      await writeFile(runtime, '// runtime 1\n')
      const env = { TMPDIR: '/tmp/one' }
      await recordRoandStartupQualification(
        slotDir,
        await roandStartupQualificationKey(slotDir, version, env, runtime)
      )

      if (changed === 'artifact') {
        await rewriteInPlace(join(slotDir, artifacts.at(-1)!))
      } else if (changed === 'runtime') {
        await rewriteInPlace(runtime)
      }
      const atLaunch = await roandStartupQualificationKey(
        slotDir,
        version,
        changed === 'environment' ? { TMPDIR: '/tmp/two' } : env,
        runtime
      )

      expect(await consumeRoandStartupQualification(slotDir, atLaunch)).toBe(false)
    }
  )

  it.each([
    ['ROAN_USE_RUST_PTY_HOST', { ROAN_USE_RUST_PTY_HOST: '1' }, { ROAN_USE_RUST_PTY_HOST: '0' }],
    [
      'ROAN_TERMINAL_HOST_BIN',
      { ROAN_TERMINAL_HOST_BIN: '/a/roan-terminal-host' },
      { ROAN_TERMINAL_HOST_BIN: '/b/roan-terminal-host' }
    ]
  ] as const)(
    'invalidates qualification when %s changes',
    async (_name, initialEnv, changedEnv) => {
      const { slotDir, version, userDataPath } = await createQualifiableRoandSlot()
      const runtime = join(userDataPath, 'node')
      await writeFile(runtime, '// runtime 1\n')
      await recordRoandStartupQualification(
        slotDir,
        await roandStartupQualificationKey(slotDir, version, initialEnv, runtime)
      )

      const atLaunch = await roandStartupQualificationKey(slotDir, version, changedEnv, runtime)
      expect(await consumeRoandStartupQualification(slotDir, atLaunch)).toBe(false)
    }
  )
})
