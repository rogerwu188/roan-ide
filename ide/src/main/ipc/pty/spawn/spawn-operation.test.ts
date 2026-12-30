// A start takes the spawn lease of the list its workspace names, on the Home it runs in: a teammate's
// own start is never refused by, nor wakes, the owner's sleep of the Home (worktree-terminal-sleep-key.ts).
import { expect, it } from 'vitest'
import { runPtySpawn } from './spawn-operation'
import { createRuntimePtySpawnState, type RuntimePtySpawnArgs } from '../runtime/spawn-state'
import { installRoanNativeGuard } from '../../../roan/roan-native-guard'
import type { PtyRuntimeControllerDeps } from '../runtime/controller-deps'
import type { WorktreeTerminalSpawnLeaseOptions } from '../../../runtime/terminal/stop/terminal-update-admission'
import { personWorkspaceKey } from '../../../../shared/workspace/identity/person-workspace-key'

const LEASED = new Error('leased')

async function leaseOf(
  worktreeId: string,
  options: Partial<RuntimePtySpawnArgs> = {},
  refusal = LEASED
) {
  let leased: WorktreeTerminalSpawnLeaseOptions | undefined
  let target: unknown
  const runtime = {
    acquireWorktreeTerminalSpawn: async (
      leasedTarget: unknown,
      opts: WorktreeTerminalSpawnLeaseOptions
    ) => {
      target = leasedTarget
      leased = opts
      throw LEASED
    }
  }
  // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: the start reaches only these deps before its lease.
  const deps = {
    runtime,
    getLocalPtyStartupPromise: () => undefined,
    resolvePtySpawnStartupCwd: () => '/'
  } as unknown as PtyRuntimeControllerDeps
  const state = createRuntimePtySpawnState(deps, {
    cols: 80,
    rows: 24,
    ...options,
    worktreeId
  })
  await expect(
    runPtySpawn({
      state,
      prepare: async () => {},
      facts: () => ({ sessionId: undefined, paneKey: null }),
      commit: async () => {
        throw new Error('unreachable')
      }
    })
  ).rejects.toBe(refusal)
  return { list: leased?.list, target }
}

it('takes the spawn lease of the list its workspace names, on the Home it runs in', async () => {
  const home = 'folder:f-1'
  const own = personWorkspaceKey({
    folderWorkspaceId: 'f-1',
    botId: 'bot-1',
    accountId: 'account-1'
  })
  expect(await leaseOf(own)).toEqual({
    list: 'teammate:bot-1:account-1',
    target: expect.objectContaining({ id: home })
  })
  expect(await leaseOf(home)).toEqual({
    list: 'host',
    target: expect.objectContaining({ id: home })
  })
})

it('blocks IDE agent launches and restores before acquiring a terminal, but admits ordinary shells', async () => {
  const denied = new Error('native execution denied')
  const restore = installRoanNativeGuard(async () => {
    throw denied
  })
  try {
    await leaseOf('folder:f-1', { launchAgent: 'claude', command: 'custom-command' }, denied)
    await leaseOf('folder:f-1', { command: 'codex exec "test"' }, denied)
    await leaseOf(
      'folder:f-1',
      {
        connectionId: 'ssh-host',
        command: 'claude --resume example',
        resumeOrigin: 'saved'
      },
      denied
    )
    await leaseOf('folder:f-1', { env: { ROAN_SEQUENCED_STARTUP_COMMAND: 'codex' } }, denied)
    await leaseOf('folder:f-1', { sessionId: 'shell-1' })
    await leaseOf('folder:f-1', { command: 'echo claude' })
  } finally {
    restore()
  }
})
