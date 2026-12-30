// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import {
  holdBrowserAttachmentFiles,
  releaseBrowserAttachmentFiles
} from '@/lib/files/drop/browser-attachment-files'
import { applyRoanAuthStatus } from '../../roan/roan-auth-state'
import { getRoanUiState } from '../../roan/roan-ui-state'
import { ChatDraft } from '../../roan/project-chat'
import { NativeExecutionArea, type NativeExecutionInfo } from './NativeExecutionArea'
import { poolHandoff } from './pool-handoff'

const store = vi.hoisted(() => ({
  draft: { text: '继续检查', images: [] as { id: string; path: string }[] },
  pending: [] as string[],
  read: vi.fn()
}))
vi.mock('../drafts/native-chat-composer-draft-store', () => ({
  readNativeChatComposerDraft: () => store.draft
}))
vi.mock('../attachments/chips/native-chat-pending-attachment-cache', () => ({
  nativeChatPendingAttachmentSnapshot: () => store.pending
}))
vi.mock('@/runtime/files/reads/runtime-paged-file-read', () => ({
  readRuntimeFileBytes: store.read,
  previewableBinaryMimeType: () => null
}))
vi.mock('@/components/bots/use-bot-host-label', () => ({ useBotHostLabel: () => '本机' }))
vi.mock('@/store/use-app-store-keys', () => ({ useAppStoreFieldsWhen: () => null }))
vi.mock('@/lib/workspace/ownership/worktree-runtime-owner-state', () => ({
  workspaceOwnerKeys: []
}))
vi.mock('@/lib/workspace/ownership/resolved-worktree-execution-host', () => ({
  getResolvedExecutionHostIdForWorktree: () => null
}))

const execution: NativeExecutionInfo = {
  scope: 'session-demo',
  worktreeId: 'repo-demo',
  agent: 'codex',
  hostId: 'local',
  accountBlocked: true,
  messages: [
    {
      id: '1',
      role: 'user',
      timestamp: null,
      source: 'transcript',
      blocks: [{ type: 'text', text: '修复图例' }]
    },
    {
      id: '2',
      role: 'assistant',
      timestamp: null,
      source: 'transcript',
      blocks: [
        { type: 'text', text: '已定位' },
        { type: 'image-ref', path: '/do-not-read' },
        { type: 'text', text: 'quota', failure: { kind: 'usageLimitReached' } }
      ]
    }
  ]
}
afterEach(() => {
  cleanup()
  applyRoanAuthStatus(null)
  releaseBrowserAttachmentFiles(store.draft.images.map((image) => image.path))
  store.draft.images = []
  store.pending = []
})
it('continues a quota stop with history and the untouched attachment, without sending', async () => {
  await setRendererUiLanguage('zh')
  applyRoanAuthStatus({
    configured: true,
    reviewOwner: 'demo',
    me: { role: 'admin', name: 'demo' },
    baseUrl: 'https://dispatch.invalid',
    localExecutionEnabled: true,
    source: 'none',
    keyPrefix: null
  })
  const file = new File(['chart'], 'chart.png', { type: 'image/png' })
  const [path] = holdBrowserAttachmentFiles([file])
  store.draft.images = [{ id: 'figure', path }]
  render(<NativeExecutionArea execution={execution}>composer</NativeExecutionArea>)
  fireEvent.click(screen.getByRole('button', { name: '改用算力池继续' }))
  await waitFor(() => expect(getRoanUiState().poolEntry?.prompt).toBe('继续检查'))
  const entry = getRoanUiState().poolEntry
  expect(entry?.history).toEqual([
    { role: 'user', text: '修复图例' },
    { role: 'assistant', text: '已定位' }
  ])
  expect(entry?.worktreeId).toBe('repo-demo')
  expect(entry?.files?.[0]).toBe(file)
  expect(store.read).not.toHaveBeenCalled()
  expect(store.draft.images[0].path).toBe(path)
})

it.each([
  ['zh', '我：', 'AI：'],
  ['en', 'Me: ', 'AI: '],
  ['es', 'Yo: ', 'IA: '],
  ['ko', '나: ', 'AI: ']
] as const)(
  'round-trips both sides of a handoff in %s without merging the editable draft',
  async (language, me, ai) => {
    await setRendererUiLanguage(language)
    const entry = await poolHandoff(execution)
    const draft = new ChatDraft({ expectedOwner: 'demo', project: 'charts' }, null)
    draft.stage(entry)
    expect(draft.snapshot().text).toBe('继续检查')
    draft.edit('检查图例和坐标轴')
    const task = await draft.send(
      {
        submitTask: async ({ project, prompt }) => ({
          ok: true,
          task: { id: 'first', kind: 'run', status: 'queued', project, prompt }
        })
      },
      () => 'key'
    )
    expect(task?.prompt).toBe(`${me}修复图例\n\n${ai}已定位\n\n检查图例和坐标轴`)
    expect(draft.snapshot().history).toBeUndefined()
    expect(store.draft.text).toBe('继续检查')
  }
)

it('keeps the owner’s visible takeover request and later user turns, excluding notice text', async () => {
  const entry = await poolHandoff({
    ...execution,
    messages: [
      {
        id: '0',
        role: 'user',
        source: 'transcript',
        timestamp: null,
        roanNotice: 'took-over',
        tookOver: { workspace: 'charts', goal: '核对图表' },
        blocks: [{ type: 'text', text: 'internal notice' }]
      },
      ...(execution.messages ?? []),
      {
        id: '3',
        role: 'user',
        source: 'transcript',
        timestamp: null,
        blocks: [{ type: 'text', text: '再检查深色模式' }]
      }
    ]
  })
  expect(entry.history).toEqual([
    { role: 'user', text: '核对图表' },
    { role: 'user', text: '修复图例' },
    { role: 'assistant', text: '已定位' },
    { role: 'user', text: '再检查深色模式' }
  ])
})

it('refuses a partial transfer while a native attachment is still being saved', async () => {
  store.pending = ['pending']
  await expect(poolHandoff(execution)).rejects.toThrow()
})
