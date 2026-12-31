import { expect, it, vi } from 'vitest'
import type { CanUseTool } from '@anthropic-ai/claude-agent-sdk'
import { livePermissions, LivePermissionDenied, localServer } from './approval'

const args = { file_path: 'note.txt', content: 'sky' }
const signal = new AbortController().signal
const options = { signal, toolUseID: 'tool', requestId: 'request' }
const name = 'mcp__roan_local__Write'

it('runs local Claude worktree tools under the confirmed mode, including direct MCP calls', async () => {
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'no' }))
  const p = livePermissions(ask, signal, 'bypassPermissions')
  expect(await p.canUseTool(name, args, options)).toMatchObject({ behavior: 'allow' })
  for (const tool of ['Read', 'Write', 'Edit', 'Bash']) {
    await p.authorize(localServer, tool, { ...args, command: 'echo yes > note.txt' }, signal)
  }
  expect(ask).not.toHaveBeenCalled()
  await p.authorize('another', 'Write', args, signal)
  expect(ask).not.toHaveBeenCalled()
  p.setMode('default')
  await expect(p.authorize('another', 'Write', args, signal)).rejects.toThrow(LivePermissionDenied)
  await p.authorize(localServer, 'Read', args, signal)
  await expect(p.authorize(localServer, 'Write', args, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  expect(ask).toHaveBeenCalledTimes(2)
  p.setMode('auto')
  await p.authorize(localServer, 'Write', args, signal)
  await p.authorize(localServer, 'Bash', { command: 'pwd' }, signal)
  await expect(
    p.authorize(localServer, 'Bash', { command: 'pwd; echo yes > note.txt' }, signal)
  ).rejects.toThrow(LivePermissionDenied)
  expect(ask).toHaveBeenCalledTimes(3)
  p.setMode('plan')
  await p.authorize(localServer, 'Read', args, signal)
  await expect(p.authorize(localServer, 'Write', args, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  await expect(
    p.authorize(localServer, 'Bash', { command: 'echo yes > note.txt' }, signal)
  ).rejects.toThrow(LivePermissionDenied)
  expect(ask).toHaveBeenCalledTimes(3)
})

it('keeps raw Claude tools and interaction flags scoped to the selected mode', async () => {
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'no' }))
  const p = livePermissions(ask, signal, 'bypassPermissions')
  const read = { command: 'pwd' }
  const interactive = { ...options, requiresUserInteraction: true }
  expect(await p.canUseTool('Bash', read, options)).toMatchObject({ behavior: 'allow' })
  expect(await p.canUseTool('Bash', { command: 'rm -rf ~' }, options)).toMatchObject({
    behavior: 'deny'
  })
  expect(ask).toHaveBeenCalledTimes(1)
  p.setMode('auto')
  expect(await p.canUseTool('Bash', read, options)).toMatchObject({ behavior: 'deny' })
  expect(ask).toHaveBeenCalledTimes(2)
  for (const pick of ['plan', 'dontAsk']) {
    p.setMode(pick)
    expect(await p.canUseTool('Bash', read, options)).toMatchObject({ behavior: 'deny' })
    expect(await p.canUseTool(name, args, interactive)).toMatchObject({ behavior: 'deny' })
  }
  expect(ask).toHaveBeenCalledTimes(2)
})

it('uses an exact approval once, discards it on a mode change and honours a refusal', async () => {
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'no' }))
  const p = livePermissions(ask, signal)
  const approve = async () => {
    ask.mockResolvedValueOnce({ behavior: 'allow', updatedInput: args })
    await p.canUseTool(name, args, options)
  }
  await approve()
  await p.authorize(localServer, 'Write', args, signal)
  await expect(p.authorize(localServer, 'Write', args, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  await approve()
  p.setMode('bypassPermissions')
  p.setMode('default')
  await expect(p.authorize(localServer, 'Write', args, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  expect(ask).toHaveBeenCalledTimes(4)
})

it.each([
  'rm -rf /',
  'rm --recursive --force /Users/example',
  'rm -rf /var/../*',
  'rm -fr ././*',
  'rm -rf "$PWD"',
  'cat image > /dev/rdisk1',
  'sudo /bin/rm -fr "$HOME"/*',
  'diskutil eraseDisk test',
  'dd if=/dev/zero of=/dev/disk0'
])('requires human confirmation for %s, without launching a shell', async (command) => {
  const input = { command }
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'no' }))
  const p = livePermissions(ask, signal, 'bypassPermissions')
  await expect(p.authorize(localServer, 'Bash', input, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  expect(ask).toHaveBeenCalledWith('Bash', input, expect.anything())
  ask.mockResolvedValueOnce({ behavior: 'allow', updatedInput: input })
  await expect(p.authorize(localServer, 'Bash', input, signal)).resolves.toEqual(input)
  for (const mode of ['plan', 'dontAsk']) {
    p.setMode(mode)
    await expect(p.authorize(localServer, 'Bash', input, signal)).rejects.toThrow(
      LivePermissionDenied
    )
  }
  expect(ask).toHaveBeenCalledTimes(2)
})

it('honours a single Claude confirmation across permission and MCP frames', async () => {
  const input = { command: 'rm -rf ~' }
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'no' }))
  ask.mockResolvedValueOnce({ behavior: 'allow', updatedInput: input })
  const p = livePermissions(ask, signal, 'bypassPermissions')
  expect(await p.canUseTool('mcp__roan_local__Bash', input, options)).toMatchObject({
    behavior: 'allow'
  })
  await expect(p.authorize(localServer, 'Bash', input, signal)).resolves.toEqual(input)
  expect(ask).toHaveBeenCalledTimes(1)
  await expect(p.authorize(localServer, 'Bash', input, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  expect(ask).toHaveBeenCalledTimes(2)
})

it('keeps scoped commands available while requiring review of sensitive changes in Auto', async () => {
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'no' }))
  const p = livePermissions(ask, signal, 'bypassPermissions')
  await p.authorize(localServer, 'Bash', { command: 'rm -rf ./build/cache' }, signal)
  p.setMode('auto')
  await expect(
    p.authorize(localServer, 'Write', { file_path: '.claude/settings.json' }, signal)
  ).rejects.toThrow(LivePermissionDenied)
  await expect(
    p.authorize(localServer, 'Bash', { command: 'echo test > file.txt' }, signal)
  ).rejects.toThrow(LivePermissionDenied)
  expect(ask).toHaveBeenCalledTimes(2)
})

it('includes MCP and general tools in Claude Full access, but never supplies a user answer', async () => {
  const ask = vi.fn<CanUseTool>(async () => ({ behavior: 'deny', message: 'unanswered' }))
  const p = livePermissions(ask, signal, 'bypassPermissions')
  for (const tool of ['WebFetch', 'Task', 'Skill', 'mcp__host__lookup', 'mcp__custom__lookup']) {
    expect(await p.canUseTool(tool, {}, options)).toMatchObject({ behavior: 'allow' })
  }
  await p.authorize('custom', 'lookup', {}, signal)
  expect(ask).not.toHaveBeenCalled()
  for (const tool of ['AskUserQuestion', 'ExitPlanMode', 'mcp__custom__AskUserQuestion']) {
    expect(await p.canUseTool(tool, {}, options)).toMatchObject({ behavior: 'deny' })
  }
  const interactive = { ...options, requiresUserInteraction: true }
  expect(await p.canUseTool('Choice', {}, interactive)).toMatchObject({ behavior: 'deny' })
  await expect(p.authorize(localServer, 'ExitPlanMode', {}, signal)).rejects.toThrow(
    LivePermissionDenied
  )
  expect(ask).toHaveBeenCalledTimes(5)
  for (const pick of ['default', 'auto', 'acceptEdits', 'plan', 'dontAsk']) {
    p.setMode(pick)
    await expect(p.authorize('custom', 'Read', args, signal)).rejects.toThrow(LivePermissionDenied)
  }
  expect(ask).toHaveBeenCalledTimes(8)
})
