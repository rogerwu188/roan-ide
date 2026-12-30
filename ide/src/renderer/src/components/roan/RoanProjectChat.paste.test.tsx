// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeAll, afterEach, it, vi } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import { strict as assert } from 'node:assert'
import type {
  RoanApi,
  RoanChatAttachmentRemoveInput,
  RoanChatAttachmentUploadInput,
  RoanChatAttachmentUploadResult,
  RoanSubmitInput,
  RoanSubmitResult
} from '../../../../shared/roan/types'
import { MAX_CHAT_ATTACHMENT_BYTES, MAX_DRAFT_FILES } from '../../../../shared/roan/chat-limits'
import { TooltipProvider } from '../ui/tooltip'
import { ChatComposer } from './RoanProjectChat'
import { ChatDraft } from './project-chat'
import { applyRoanAuthStatus } from './roan-auth-state'
import { applyRoanProjectOptions, resetRoanProjects, selectRoanProject } from './roan-project-state'
import { roanUi } from './roan-ui-state'

beforeAll(() => setRendererUiLanguage('zh'))

const originalApi = Object.getOwnPropertyDescriptor(window, 'api')
const scope = { project: 'p-123', expectedOwner: 'owner-a' }
const settings = {
  baseUrl: 'https://dispatch.invalid',
  localExecutionEnabled: false,
  pluginMarketplaceEnabled: false,
  autoUpdateEnabled: false
}
type Upload = RoanChatAttachmentUploadInput

function authStatus(owner = scope.expectedOwner) {
  return {
    reviewOwner: owner,
    configured: true,
    baseUrl: settings.baseUrl,
    me: { name: owner },
    source: 'none' as const,
    keyPrefix: null
  }
}

function signIn(owner = scope.expectedOwner): void {
  applyRoanAuthStatus(authStatus(owner))
  roanUi.openPanel('tasks')
  roanUi.selectTask(null)
  applyRoanProjectOptions([{ name: scope.project, display_name: '展示名称' }, { name: 'p-456' }])
  selectRoanProject(scope.project)
}

function mount(
  options: {
    upload?: (input: Upload, call: number) => Promise<RoanChatAttachmentUploadResult>
    withUpload?: boolean
    enabled?: boolean
  } = {}
) {
  const uploads: Upload[] = []
  const removes: RoanChatAttachmentRemoveInput[] = []
  const submits: RoanSubmitInput[] = []
  const spies = {
    getPathForFile: vi.fn((file: File) => `/home/exampleuser/private/${file.name}`),
    readClipboardPasteContent: vi.fn(async () => ({
      text: '',
      filePaths: [],
      linkHtml: '',
      hasImage: true
    })),
    readClipboardText: vi.fn(async () => 'background clipboard text'),
    clipboardHasImage: vi.fn(async () => true),
    performNativePaste: vi.fn()
  }
  const api: Partial<RoanApi> = {
    getAuthStatus: async () => authStatus(),
    updateSettings: async () => settings,
    uploadChatAttachment:
      options.withUpload === false
        ? undefined
        : async (input: Upload) => {
            uploads.push(input)
            if (options.upload) {
              return options.upload(input, uploads.length)
            }
            return { ok: true, id: `a_${uploads.length}`, draftId: 't_draft' }
          },
    removeChatAttachment: async (input) => {
      removes.push(input)
      return { ok: true }
    },
    submitTask: async (input: RoanSubmitInput): Promise<RoanSubmitResult> => {
      submits.push(input)
      return { ok: false }
    },
    saveChatOutput: async () => ({ ok: true })
  }
  Object.defineProperty(window, 'api', {
    configurable: true,
    value: {
      roan: api,
      fs: { getPathForFile: spies.getPathForFile },
      ui: {
        readClipboardPasteContent: spies.readClipboardPasteContent,
        readClipboardText: spies.readClipboardText,
        clipboardHasImage: spies.clipboardHasImage,
        performNativePaste: spies.performNativePaste
      }
    }
  })
  signIn()
  const draft = new ChatDraft(scope, null)
  const drafts = { pool: draft, local: draft, ssh: draft, newPool: draft }
  const view = render(
    <TooltipProvider>
      <ChatComposer
        drafts={drafts}
        task={null}
        enabled={options.enabled !== false}
        accepted={() => undefined}
      />
    </TooltipProvider>
  )
  return { ...view, api, draft, uploads, removes, submits, spies }
}

afterEach(() => {
  cleanup()
  window.localStorage.clear()
  roanUi.resetAccount()
  resetRoanProjects()
  applyRoanAuthStatus(null)
  if (originalApi) {
    Object.defineProperty(window, 'api', originalApi)
  } else {
    Reflect.deleteProperty(window, 'api')
  }
})

function editor(): HTMLTextAreaElement {
  return screen.getByLabelText('项目消息')
}

function file(name: string, type: string, bytes: number[]): File {
  return new File([new Uint8Array(bytes)], name, { type })
}

function transfer(files: File[] = [], text = ''): DataTransfer {
  const data = new DataTransfer()
  for (const item of files) {
    data.items.add(item)
  }
  if (text) {
    data.setData('text/plain', text)
  }
  return data
}

function pasteWith(target: HTMLElement, data: DataTransfer): ClipboardEvent {
  const event = new ClipboardEvent('paste', {
    clipboardData: data,
    bubbles: true,
    cancelable: true
  })
  act(() => {
    target.dispatchEvent(event)
  })
  return event
}

function pasteRaw(target: HTMLElement, clipboardData: unknown): ClipboardEvent {
  const event = new ClipboardEvent('paste', { bubbles: true, cancelable: true })
  Object.defineProperty(event, 'clipboardData', { configurable: true, value: clipboardData })
  act(() => {
    target.dispatchEvent(event)
  })
  return event
}

async function settled(draft: ChatDraft, uploads: Upload[], count: number): Promise<void> {
  await waitFor(() => assert.equal(uploads.length, count))
  await waitFor(() => assert.equal(draft.snapshot().busy, ''))
}

it('uploads a pasted screenshot once through draft.upload, keeps the draft, and never auto-sends', async () => {
  const { draft, uploads, submits, spies } = mount()
  const shot = file('image.png', 'image/png', [137, 80, 78, 71])
  const event = pasteWith(editor(), transfer([shot]))
  assert.equal(event.defaultPrevented, true)
  await settled(draft, uploads, 1)
  assert.deepEqual(uploads[0], {
    draftId: undefined,
    ...scope,
    name: 'image.png',
    mime: 'image/png',
    bytes: new Uint8Array([137, 80, 78, 71])
  })
  assert.deepEqual(
    draft.snapshot().items.map((item) => item.name),
    ['image.png']
  )
  assert.equal(editor().value, '')
  assert.equal(submits.length, 0)
  for (const spy of Object.values(spies)) {
    assert.equal(spy.mock.calls.length, 0)
  }
})

it('names an unnamed screenshot and accepts common image types', async () => {
  const { draft, uploads } = mount()
  const unnamed = new File([new Uint8Array([1, 2])], '', { type: 'image/png' })
  pasteWith(editor(), transfer([unnamed]))
  await settled(draft, uploads, 1)
  assert.match(uploads[0].name, /^roan-paste-\d+-1-[0-9a-f-]{36}\.png$/)
  assert.equal(uploads[0].mime, 'image/png')
  assert.deepEqual(Array.from(uploads[0].bytes), [1, 2])

  for (const [name, type] of [
    ['照片.jpg', 'image/jpeg'],
    ['图.webp', 'image/webp'],
    ['动图.gif', 'image/gif']
  ]) {
    pasteWith(editor(), transfer([file(name, type, [7])]))
    await waitFor(() => assert.equal(draft.snapshot().busy, ''))
  }
  await settled(draft, uploads, 4)
  assert.deepEqual(
    uploads.slice(1).map((input) => [input.name, input.mime]),
    [
      ['照片.jpg', 'image/jpeg'],
      ['图.webp', 'image/webp'],
      ['动图.gif', 'image/gif']
    ]
  )
  assert.deepEqual(
    uploads.map((input) => input.draftId),
    [undefined, 't_draft', 't_draft', 't_draft']
  )
})

it('attaches multiple copied files in order, collapsing duplicates from one event', async () => {
  const { draft, uploads } = mount()
  const first = file('报告.pdf', 'application/pdf', [1])
  const second = file('数据.csv', 'text/csv', [2, 3])
  // The same clipboard event exposes each file through both items and files.
  const data = transfer([first, second])
  const event = new ClipboardEvent('paste', {
    clipboardData: data,
    bubbles: true,
    cancelable: true
  })
  act(() => {
    editor().dispatchEvent(event)
  })
  act(() => {
    editor().dispatchEvent(event)
  })
  await settled(draft, uploads, 2)
  assert.deepEqual(
    uploads.map((input) => input.name),
    ['报告.pdf', '数据.csv']
  )
  assert.deepEqual(
    uploads.map((input) => input.mime),
    ['application/pdf', 'text/csv']
  )

  // Repeated entries inside one clipboard payload collapse too.
  const repeated = pasteRaw(editor(), {
    items: [
      { kind: 'file', type: 'image/png', getAsFile: () => first },
      { kind: 'file', type: 'image/png', getAsFile: () => first },
      { kind: 'string', type: 'text/plain', getAsFile: () => null }
    ],
    files: [first, first, second],
    getData: () => ''
  })
  assert.equal(repeated.defaultPrevented, true)
  await settled(draft, uploads, 3)
  assert.deepEqual(
    uploads.map((input) => input.name),
    ['报告.pdf', '数据.csv', '报告.pdf']
  )
})

it('falls back to clipboardData.files when items carry no file', async () => {
  const { draft, uploads } = mount()
  const a = file('a.txt', 'text/plain', [1])
  const b = file('b.txt', 'text/plain', [2])
  pasteRaw(editor(), { items: [], files: [a, b, a], getData: () => '' })
  await settled(draft, uploads, 2)
  assert.deepEqual(
    uploads.map((input) => input.name),
    ['a.txt', 'b.txt']
  )
})

it('keeps plain text as the default paste and leaves the + picker working', async () => {
  const { container, draft, uploads } = mount()
  const event = pasteWith(editor(), transfer([], '普通文本'))
  assert.equal(event.defaultPrevented, false)
  assert.equal(uploads.length, 0)
  // The browser's default paste inserts the text and fires change.
  fireEvent.change(editor(), { target: { value: '普通文本' } })
  assert.equal(draft.snapshot().text, '普通文本')

  const picker = container.querySelector<HTMLInputElement>('input[type=file]')!
  const click = vi.spyOn(picker, 'click')
  fireEvent.click(screen.getByRole('button', { name: '附加文件' }))
  assert.equal(click.mock.calls.length, 1)
  fireEvent.change(picker, { target: { files: [file('加号.png', 'image/png', [5])] } })
  await settled(draft, uploads, 1)
  assert.equal(uploads[0].name, '加号.png')
  assert.equal(draft.snapshot().text, '普通文本')
})

it('keeps real text in a mixed paste without pasting copied-file labels or local paths', async () => {
  const { draft, uploads, spies } = mount()
  const mixed = pasteWith(editor(), transfer([file('图.png', 'image/png', [1])], '请看这张图'))
  assert.equal(mixed.defaultPrevented, false)
  await settled(draft, uploads, 1)
  fireEvent.change(editor(), { target: { value: '请看这张图' } })
  assert.equal(draft.snapshot().text, '请看这张图')
  assert.deepEqual(
    draft.snapshot().items.map((item) => item.name),
    ['图.png']
  )

  const labelOnly = pasteWith(editor(), transfer([file('截图.png', 'image/png', [2])], '截图.png'))
  assert.equal(labelOnly.defaultPrevented, true)
  await settled(draft, uploads, 2)
  assert.equal(draft.snapshot().text, '请看这张图')

  for (const label of [
    '/home/exampleuser/Desktop/本地.png',
    'file:///home/exampleuser/Desktop/%E6%9C%AC%E5%9C%B0.png',
    'C:\\Users\\example\\本地.png'
  ]) {
    const event = pasteWith(editor(), transfer([file('本地.png', 'image/png', [3])], label))
    assert.equal(event.defaultPrevented, true)
    await waitFor(() => assert.equal(draft.snapshot().busy, ''))
  }
  // A screenshot tool may name the saved file differently from the image file it exposes.
  const savedPath = pasteWith(
    editor(),
    transfer(
      [file('image.png', 'image/png', [4])],
      '/home/exampleuser/Desktop/Screenshot 2026-12-21 at 10.00.00.png'
    )
  )
  assert.equal(savedPath.defaultPrevented, true)
  await waitFor(() => assert.equal(draft.snapshot().busy, ''))
  await waitFor(() => assert.equal(uploads.length, 6))
  assert.equal(draft.snapshot().text, '请看这张图')
  assert.equal(spies.getPathForFile.mock.calls.length, 0)
  assert.ok(!JSON.stringify(draft.snapshot()).includes('/Users/'))
})

it('never treats path-looking text without files as an attachment', async () => {
  const { draft, uploads, spies } = mount()
  const event = pasteWith(editor(), transfer([], '/home/exampleuser/Desktop/秘密.png'))
  assert.equal(event.defaultPrevented, false)
  assert.equal(uploads.length, 0)
  assert.equal(draft.snapshot().items.length, 0)
  assert.equal(spies.getPathForFile.mock.calls.length, 0)
})

it('leaves paste to the IME while composing, then accepts files again', async () => {
  const { draft, uploads } = mount()
  fireEvent.compositionStart(editor())
  const during = pasteWith(editor(), transfer([file('输入中.png', 'image/png', [1])]))
  assert.equal(during.defaultPrevented, false)
  assert.equal(uploads.length, 0)
  assert.equal(draft.snapshot().items.length, 0)
  fireEvent.compositionEnd(editor())
  pasteWith(editor(), transfer([file('输入后.png', 'image/png', [2])]))
  await settled(draft, uploads, 1)
  assert.equal(uploads[0].name, '输入后.png')
})

it('ignores pasted files while busy and does not block or duplicate the same event', async () => {
  const pending = Promise.withResolvers<RoanChatAttachmentUploadResult>()
  const { draft, uploads } = mount({
    upload: (_input, call) =>
      call === 1
        ? pending.promise
        : Promise.resolve({ ok: true, id: `a_${call}`, draftId: 't_draft' })
  })
  pasteWith(editor(), transfer([file('第一张.png', 'image/png', [1])]))
  await waitFor(() => assert.equal(uploads.length, 1))
  assert.equal(draft.snapshot().busy, '上传中…')
  const whileBusy = pasteWith(editor(), transfer([file('忙时.png', 'image/png', [2])]))
  assert.equal(whileBusy.defaultPrevented, false)
  assert.equal(uploads.length, 1)
  await act(async () => {
    pending.resolve({ ok: true, id: 'a_1', draftId: 't_draft' })
  })
  await waitFor(() => assert.equal(draft.snapshot().busy, ''))
  assert.deepEqual(
    draft.snapshot().items.map((item) => item.name),
    ['第一张.png']
  )

  const repeat = transfer([file('只一次.png', 'image/png', [3])])
  const event = new ClipboardEvent('paste', {
    clipboardData: repeat,
    bubbles: true,
    cancelable: true
  })
  act(() => {
    editor().dispatchEvent(event)
  })
  act(() => {
    editor().dispatchEvent(event)
  })
  await settled(draft, uploads, 2)
  assert.equal(uploads.filter((input) => input.name === '只一次.png').length, 1)
})

it('reuses the + picker limits for size and count before uploading anything', async () => {
  const { draft, uploads } = mount()
  const huge = file('过大.bin', 'application/octet-stream', [])
  Object.defineProperty(huge, 'size', { value: MAX_CHAT_ATTACHMENT_BYTES + 1 })
  const over = pasteWith(editor(), transfer([huge]))
  assert.equal(over.defaultPrevented, true)
  await waitFor(() => assert.match(draft.snapshot().error, /单个附件不能超过 256 MiB/))
  assert.equal(uploads.length, 0)
  assert.equal(draft.snapshot().items.length, 0)
  assert.equal(draft.snapshot().text, '')

  const tooMany = Array.from({ length: MAX_DRAFT_FILES + 1 }, (_, i) =>
    file(`第${i}.txt`, 'text/plain', [i])
  )
  pasteWith(editor(), transfer(tooMany))
  await waitFor(() =>
    assert.match(draft.snapshot().error, new RegExp(`每份草稿最多添加 ${MAX_DRAFT_FILES} 件附件`))
  )
  assert.equal(uploads.length, 0)
  assert.equal(draft.snapshot().items.length, 0)

  const full = Array.from({ length: MAX_DRAFT_FILES }, (_, i) =>
    file(`满${i}.txt`, 'text/plain', [i])
  )
  pasteWith(editor(), transfer(full))
  await settled(draft, uploads, MAX_DRAFT_FILES)
  pasteWith(editor(), transfer([file('多一个.txt', 'text/plain', [1])]))
  await waitFor(() =>
    assert.match(draft.snapshot().error, new RegExp(`每份草稿最多添加 ${MAX_DRAFT_FILES} 件附件`))
  )
  assert.equal(uploads.length, MAX_DRAFT_FILES)
  assert.equal(draft.snapshot().items.length, MAX_DRAFT_FILES)
})

it('retries and removes pasted files through the same draft controls as the + picker', async () => {
  let fail = true
  const { draft, uploads, removes } = mount({
    upload: async (_input, call) =>
      fail ? { ok: false, errorMsg: '临时失败' } : { ok: true, id: `a_${call}`, draftId: 't_draft' }
  })
  pasteWith(editor(), transfer([file('重试.png', 'image/png', [1])]))
  await waitFor(() => assert.match(draft.snapshot().error, /附件上传未完成/))
  assert.equal(uploads.length, 1)
  assert.equal(screen.getByText('未上传') !== null, true)
  fail = false
  fireEvent.click(screen.getByRole('button', { name: '重试上传' }))
  await waitFor(() => assert.equal(draft.snapshot().items[0].id, 'a_2'))
  assert.equal(draft.snapshot().error, '')
  assert.equal(uploads[1].draftId, undefined)
  fireEvent.click(screen.getByRole('button', { name: '移除' }))
  await waitFor(() => assert.equal(removes.length, 1))
  assert.deepEqual(removes[0], { ...scope, id: 'a_2' })
  assert.equal(draft.snapshot().items.length, 0)
})

it('checks authorization at paste time and stops an in-flight batch after a project or account switch', async () => {
  const pending = Promise.withResolvers<RoanChatAttachmentUploadResult>()
  const { draft, uploads } = mount({
    upload: (_input, call) =>
      call === 1
        ? pending.promise
        : Promise.resolve({ ok: true, id: `a_${call}`, draftId: 't_draft' })
  })
  pasteWith(
    editor(),
    transfer([file('一.png', 'image/png', [1]), file('二.png', 'image/png', [2])])
  )
  await waitFor(() => assert.equal(uploads.length, 1))
  act(() => selectRoanProject('p-456'))
  await act(async () => {
    pending.resolve({ ok: true, id: 'a_1', draftId: 't_draft' })
  })
  await waitFor(() => assert.equal(draft.snapshot().busy, ''))
  assert.equal(uploads.length, 1)
  assert.equal(uploads[0].project, scope.project)

  const afterSwitch = pasteWith(editor(), transfer([file('切换后.png', 'image/png', [3])]))
  assert.equal(afterSwitch.defaultPrevented, false)
  assert.equal(uploads.length, 1)

  act(() => selectRoanProject(scope.project))
  act(() => applyRoanAuthStatus(authStatus('owner-b')))
  const otherAccount = pasteWith(editor(), transfer([file('换账号.png', 'image/png', [4])]))
  assert.equal(otherAccount.defaultPrevented, false)
  assert.equal(uploads.length, 1)

  signIn()
  pasteWith(editor(), transfer([file('恢复.png', 'image/png', [5])]))
  // The new paste goes first; the pending file from the interrupted batch is retried after it.
  await settled(draft, uploads, 3)
  assert.deepEqual(
    uploads.slice(1).map((input) => input.name),
    ['恢复.png', '二.png']
  )
})

it('does nothing when the current build has no attachment API', async () => {
  const { draft, uploads } = mount({ withUpload: false })
  const event = pasteWith(editor(), transfer([file('无接口.png', 'image/png', [1])]))
  assert.equal(event.defaultPrevented, false)
  assert.equal(uploads.length, 0)
  assert.equal(draft.snapshot().items.length, 0)
  assert.match(screen.getByRole('status').textContent ?? '', /当前版本暂不支持附件/)
})

it('ignores a paste event without clipboard data or while the composer is disabled', async () => {
  const { draft, uploads } = mount()
  const empty = new ClipboardEvent('paste', { bubbles: true, cancelable: true })
  act(() => {
    editor().dispatchEvent(empty)
  })
  assert.equal(empty.defaultPrevented, false)
  assert.equal(uploads.length, 0)
  assert.equal(draft.snapshot().items.length, 0)
  cleanup()

  const disabled = mount({ enabled: false })
  const event = pasteWith(editor(), transfer([file('禁用.png', 'image/png', [1])]))
  assert.equal(event.defaultPrevented, false)
  assert.equal(disabled.uploads.length, 0)
  assert.equal(disabled.draft.snapshot().items.length, 0)
})

it('keeps distinct same-named files apart, rejects invalid sizes, and accepts an empty unnamed image', async () => {
  const { draft, uploads } = mount()
  const one = file('同名.txt', 'text/plain', [1])
  const two = file('同名.txt', 'text/plain', [2])
  pasteWith(editor(), transfer([one, two]))
  await settled(draft, uploads, 2)
  assert.deepEqual(
    uploads.map((input) => Array.from(input.bytes)),
    [[1], [2]]
  )

  const bad = file('坏.bin', 'application/octet-stream', [])
  Object.defineProperty(bad, 'size', { value: -1 })
  pasteWith(editor(), transfer([bad]))
  await waitFor(() => assert.match(draft.snapshot().error, /文件大小无效/))
  assert.equal(uploads.length, 2)
  assert.equal(draft.snapshot().items.length, 2)

  const blankName = file('   ', 'image/png', [])
  pasteWith(editor(), transfer([blankName]))
  await settled(draft, uploads, 3)
  assert.match(uploads[2].name, /^roan-paste-\d+-1-[0-9a-f-]{36}\.png$/)
  assert.equal(uploads[2].bytes.byteLength, 0)
})
