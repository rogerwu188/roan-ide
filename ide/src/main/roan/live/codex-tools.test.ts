import { tmpdir } from 'node:os'
import { mkdtemp, rm } from 'node:fs/promises'
import { join } from 'node:path'
import { expect, it, vi } from 'vitest'
import { codexTools } from './codex-tools'
import { localServer } from './approval'
import { worktreeTools } from './tool-catalog'
import type { Arguments } from './worktree'
import { codexStructuredPermissionPolicy } from '../../../shared/agent-launch/permissions/codex-permission-policy'
import { liveAutoSandbox } from './codex-permissions'
import {
  prepareCodexTurnPermission,
  codexTurnPermission
} from '../../codex/structured/turns/codex-structured-turn-permission'

it('applies GPT permissions to the next local tool, independent of worker sandbox and arguments', async () => {
  const cwd = await mkdtemp(join(tmpdir(), 'live-codex-'))
  try {
    const call = vi.fn(async () => ({ content: [] }))
    const live = await codexTools(
      [{ name: localServer, list: async () => worktreeTools, call }],
      cwd,
      new AbortController().signal,
      async () => {},
      () => 'diff'
    )
    const full = { approvalPolicy: 'never', sandboxPolicy: { type: 'dangerFullAccess' } }
    const next = ['accept', 'decline']
    const prompt = vi.fn(({ id }: { id: string | number }) => {
      live.answer({ id, result: { decision: next.shift() } })
    })
    let index = 0
    const send = (tool: string, args: Arguments) =>
      new Promise<unknown>((resolve) => {
        const handlers = live.wrap({ onServerRequest: prompt }, (reply) => {
          resolve(reply.result)
          return true
        })
        handlers.onServerRequest({
          method: 'item/tool/call',
          id: ++index,
          params: {
            ...full,
            threadId: 'thread',
            turnId: 'turn',
            callId: String(index),
            tool,
            arguments: args
          }
        })
      })
    const write = () => send('Write', { file_path: 'test.txt', content: 'hello' })
    live.wireParams('thread/start', codexStructuredPermissionPolicy('full-access'))
    expect(live.threadReply({ thread: {}, sandbox: { type: 'readOnly' } })).toMatchObject({
      sandbox: { type: 'dangerFullAccess' },
      approvalPolicy: 'never'
    })
    expect(live.wireParams('turn/start', full)).toEqual({})
    expect(await write()).toMatchObject({ success: true })
    expect(await send('Bash', { command: 'echo a > b' })).toMatchObject({ success: true })
    expect(prompt).not.toHaveBeenCalled()

    // The host here is a spy. No command ever reaches a real shell.
    next.unshift('decline', 'accept')
    expect(await send('Bash', { command: 'rm -rf /' })).toMatchObject({ success: false })
    expect(call).toHaveBeenCalledTimes(2)
    expect(await send('Bash', { command: 'dd if=/dev/zero of=/dev/disk0' })).toMatchObject({
      success: true
    })
    expect(call).toHaveBeenCalledTimes(3)
    expect(prompt).toHaveBeenCalledTimes(2)
    prompt.mockClear()
    call.mockClear()

    live.wireParams('turn/start', {
      approvalPolicy: 'on-request',
      approvalsReviewer: 'user',
      sandboxPolicy: { type: 'readOnly' }
    })
    expect(await write()).toMatchObject({ success: true })
    expect(await write()).toMatchObject({ success: false })
    expect(prompt).toHaveBeenCalledTimes(2)
    expect(call).toHaveBeenCalledTimes(1)

    const request = vi.fn()
    const session = {
      permissions: {
        acquiredMode: 'ask' as const,
        cwd,
        launchSandboxIntact: true,
        localAutoSandbox: liveAutoSandbox()
      },
      connection: { request }
    }
    await prepareCodexTurnPermission(session, 'auto')
    expect(request).not.toHaveBeenCalled()
    live.wireParams('turn/start', codexTurnPermission(session, 'auto'))
    expect(await write()).toMatchObject({ success: true })
    expect(await send('Bash', { command: 'pwd' })).toMatchObject({ success: true })
    live.wireParams('turn/start', { ...full, collaborationMode: { mode: 'plan' } })
    live.setLocalToolPermission('full-access')
    expect(await send('Read', { file_path: 'test.txt' })).toMatchObject({ success: true })
    expect(await write()).toMatchObject({ success: false })
    expect(await send('Bash', { command: 'echo a > b' })).toMatchObject({ success: false })
    expect(prompt).toHaveBeenCalledTimes(2)
    expect(call).toHaveBeenCalledTimes(4)
    expect(await send('Bash', { command: 'rm -rf ~' })).toMatchObject({ success: false })
    expect(prompt).toHaveBeenCalledTimes(2)
    live.wireParams('turn/start', {})
    expect(await write()).toMatchObject({ success: false })
    expect(prompt).toHaveBeenCalledTimes(3)
    live.setLocalToolPermission('full-access')
    expect(await write()).toMatchObject({ success: true })
    live.setLocalToolPermission('ask')
    expect(await write()).toMatchObject({ success: false })
    expect(prompt).toHaveBeenCalledTimes(4)
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
})

it('runs configured GPT MCP tools in Full access, asks for answers, and respects the next pick', async () => {
  const call = vi.fn(async () => ({ content: [] }))
  const live = await codexTools(
    [
      {
        name: 'garden',
        list: async () =>
          ['lookup', 'ExitPlanMode', 'AskUserQuestion'].map((name) => ({
            name,
            inputSchema: { type: 'object' as const }
          })),
        call
      }
    ],
    process.cwd(),
    new AbortController().signal,
    async () => {},
    () => ''
  )
  const prompt = vi.fn(({ id }: { id: string | number }) => {
    live.answer({ id, result: { decision: 'decline' } })
  })
  const run = (tool: string) =>
    new Promise<unknown>((resolve) => {
      live
        .wrap({ onServerRequest: prompt }, (response) => {
          resolve(response.result)
          return true
        })
        .onServerRequest({
          id: 1,
          method: 'item/tool/call',
          params: {
            tool: `garden-${tool}`,
            threadId: 'thread',
            turnId: 'turn',
            callId: 'call',
            arguments: {}
          }
        })
    })
  live.setLocalToolPermission('full-access')
  expect(await run('lookup')).toMatchObject({ success: true })
  expect(await run('lookup')).toMatchObject({ success: true })
  expect(prompt).not.toHaveBeenCalled()
  for (const tool of ['ExitPlanMode', 'AskUserQuestion']) {
    expect(await run(tool)).toMatchObject({ success: false })
  }
  live.setLocalToolPermission('ask')
  expect(await run('lookup')).toMatchObject({ success: false })
  expect(prompt).toHaveBeenCalledTimes(3)
  expect(call).toHaveBeenCalledTimes(2)
})
