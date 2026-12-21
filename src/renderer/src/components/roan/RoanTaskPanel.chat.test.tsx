// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, it, vi } from 'vitest'
import { strict as assert } from 'node:assert'
import type {
  RoanApi,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanTaskDetail
} from '../../../../shared/roan/types'
import { TooltipProvider } from '../ui/tooltip'
import { RoanTaskPanel } from './RoanTaskPanel'
import { applyRoanAuthStatus } from './roan-auth-state'
import { applyRoanProjectOptions, resetRoanProjects, selectRoanProject } from './roan-project-state'
import { getRoanUiState, roanUi } from './roan-ui-state'

// Keep the native bubble, IME textarea, attachment control and send button mounted.
const originalApi = Object.getOwnPropertyDescriptor(window, 'api')

const scope = { project: 'p-123', expectedOwner: 'owner-a' }
const settings = {
  baseUrl: 'https://dispatch.invalid',
  localExecutionEnabled: false,
  pluginMarketplaceEnabled: false,
  autoUpdateEnabled: false
}

function login(owner: string): void {
  applyRoanAuthStatus({
    reviewOwner: owner, configured: true, baseUrl: settings.baseUrl,
    me: { name: owner }, source: 'none', keyPrefix: null
  })
  roanUi.openPanel('tasks')
}

function turn(id: string, prompt: string, parent?: string): RoanTaskDetail {
  return {
    id, project: scope.project, kind: 'run', title: prompt, prompt, continued_from: parent,
    status: 'succeeded', result: { final_text: '答复 ' + id }
  }
}

function mount(
  page: RoanTaskDetail[] = [],
  older: RoanTaskDetail[] = [],
  pending?: Promise<RoanSubmitResult>
) {
  const tasks = new Map([...page, ...older].map(task => [task.id, task]))
  const requests: RoanSubmitInput[] = []
  const uploads: Parameters<NonNullable<RoanApi['uploadChatAttachment']>>[0][] = []
  const saves: Parameters<NonNullable<RoanApi['saveChatOutput']>>[0][] = []
  const reads: string[] = []
  const submit = async (input: RoanSubmitInput): Promise<RoanSubmitResult> => {
    requests.push(input)
    if (pending && requests.length === 1) return pending
    const task = { ...turn('sent-' + tasks.size, input.prompt, input.continueFrom), project: input.project }
    tasks.set(task.id, task)
    // Deliberately leave the list stale. The right pane must follow the accepted ID.
    return { ok: true, task }
  }
  const api = {
    getAuthStatus: async () => ({
      reviewOwner: scope.expectedOwner, configured: true, baseUrl: settings.baseUrl,
      me: { name: scope.expectedOwner }, source: 'none', keyPrefix: null
    }),
    updateSettings: async () => settings,
    listTasks: async () => ({ ok: true, tasks: page }),
    listEvents: async () => ({ ok: true, events: [] }),
    getTaskEvents: async () => ({ ok: true, events: [] }),
    getTask: async id => {
      reads.push(id)
      return { ok: tasks.has(id), task: tasks.get(id) }
    },
    submitTask: submit,
    uploadChatAttachment: async input => {
      uploads.push(input)
      return { ok: true, id: 'a_0000000000000001', draftId: 't_0000000000000001' }
    },
    saveChatOutput: async input => {
      saves.push(input)
      return { ok: true }
    }
  } satisfies Partial<RoanApi>
  Object.defineProperty(window, 'api', { configurable: true, value: { roan: api } })
  login(scope.expectedOwner)
  applyRoanProjectOptions([{ name: scope.project, display_name: '展示名称' }, { name: 'p-456' }])
  const view = render(<TooltipProvider><RoanTaskPanel drafts={new Map()} /></TooltipProvider>)
  assert.equal(screen.queryByLabelText('项目消息'), null)
  act(() => selectRoanProject(scope.project))
  return { ...view, tasks, reads, requests, uploads, saves }
}

afterEach(() => {
  cleanup()
  roanUi.resetAccount()
  resetRoanProjects()
  applyRoanAuthStatus(null)
  if (originalApi) Object.defineProperty(window, 'api', originalApi)
  else Reflect.deleteProperty(window, 'api')
})

function editor(): HTMLTextAreaElement {
  return screen.getByLabelText('项目消息')
}

function type(text: string): void {
  fireEvent.change(editor(), { target: { value: text } })
}

function enter(): void {
  fireEvent.keyDown(editor(), { key: 'Enter', code: 'Enter' })
}

it('sends a project-only first turn with an image and follows it without a list refresh', async () => {
  const { container, uploads, requests, tasks, reads } = mount()
  const picker = container.querySelector<HTMLInputElement>('input[type=file]')!
  const image = new File([new Uint8Array([1, 2, 3])], '示例.png', { type: 'image/png' })
  fireEvent.change(picker, { target: { files: [image] } })
  await waitFor(() => assert.equal(uploads.length, 1))
  assert.deepEqual(uploads[0], {
    draftId: undefined,
    ...scope, name: '示例.png', mime: 'image/png', bytes: new Uint8Array([1, 2, 3])
  })
  type('请分析附图')
  fireEvent.compositionStart(editor())
  enter()
  fireEvent.compositionEnd(editor())
  fireEvent.keyDown(editor(), { key: 'Enter', shiftKey: true })
  assert.equal(requests.length, 0)
  fireEvent.click(screen.getByRole('button', { name: '发送' }))
  await screen.findByText('答复 sent-0')
  assert.ok(requests[0].idempotencyKey)
  assert.deepEqual(requests[0], {
    ...scope, prompt: '请分析附图', attachments: ['a_0000000000000001'],
    idempotencyKey: requests[0].idempotencyKey
  })
  assert.equal(getRoanUiState().selectedTaskId, 'sent-0')
  const draft = '下一轮的中文草稿。'.repeat(180)
  editor().focus()
  type(draft)
  editor().setSelectionRange(7, 12)
  tasks.set('sent-0', { ...tasks.get('sent-0')!, result: { final_text: '轮询后的结果' } })
  const beforePoll = reads.length
  await act(async () => { document.dispatchEvent(new Event('visibilitychange')) })
  await screen.findByText('轮询后的结果')
  assert.ok(reads.length > beforePoll)
  assert.equal(document.activeElement, editor())
  assert.equal(editor().value, draft)
  assert.deepEqual([editor().selectionStart, editor().selectionEnd], [7, 12])
})

it('follows only the chosen fork across the page boundary, then starts independently', async () => {
  const old = turn('old', '跨页原文', 'root')
  old.attachments = [{
    role: 'output', task_id: 'old', id: 'output', status: 'ready', name: '结果.png',
    download_url: 'https://storage.invalid/private'
  }]
  const { requests, saves } = mount(
    [turn('left', '甲分支', 'old'), turn('right', '乙分支', 'old')],
    [old, turn('root', '最初原文')]
  )
  const list = within(screen.getByTestId('roan-task-list'))
  fireEvent.click(await list.findByText('甲分支'))
  await screen.findByText('最初原文')
  assert.equal(screen.queryByText('答复 right'), null)
  assert.ok(!document.body.innerHTML.includes('storage.invalid'))
  fireEvent.click(screen.getByText('下载'))
  assert.deepEqual(saves, [{ ...scope, taskId: 'old', id: 'output' }])
  type('第一问')
  enter()
  await screen.findByText('答复 sent-4')
  type('再追问\n补充一行')
  enter()
  await screen.findByText('答复 sent-5')
  await screen.findByText('跨页原文')
  fireEvent.click(screen.getByText('＋ 新对话'))
  type('独立消息')
  enter()
  await screen.findByText('答复 sent-6')
  assert.equal(screen.queryByText('跨页原文'), null)
  assert.deepEqual(requests.map(input => input.continueFrom), ['left', 'sent-4', undefined])
  assert.deepEqual(requests.map(input => input.prompt), ['第一问', '再追问\n补充一行', '独立消息'])
  assert.equal(new Set(requests.map(input => input.idempotencyKey)).size, 3)
})

it.each(['project', 'account'])('isolates old details and delayed sends on %s change', async change => {
  const pending = Promise.withResolvers<RoanSubmitResult>()
  const { requests } = mount([turn('old', '原任务')], [], pending.promise)
  fireEvent.click(await screen.findByText('原任务'))
  await screen.findByText('答复 old')
  type('旧对话追问')
  enter()
  enter()
  act(() => {
    if (change === 'project') selectRoanProject('p-456')
    else login('owner-b')
  })
  assert.equal(screen.queryByText('答复 old'), null)
  assert.equal(editor().value, '')
  type('新的草稿')
  await act(async () => { pending.resolve({ ok: true, task: turn('late', '旧对话追问', 'old') }) })
  assert.equal(getRoanUiState().selectedTaskId, null)
  assert.equal(editor().value, '新的草稿')
  assert.deepEqual(requests.map(t => t.prompt), ['旧对话追问'])
  enter()
  await waitFor(() => assert.equal(requests.length, 2))
  assert.ok(requests[1].idempotencyKey)
  assert.deepEqual(requests[1], {
    expectedOwner: change === 'account' ? 'owner-b' : scope.expectedOwner,
    project: change === 'project' ? 'p-456' : scope.project,
    prompt: '新的草稿', idempotencyKey: requests[1].idempotencyKey
  })
})

it('keeps drafts separate and opens only the confirmed native target without a pool request', async () => {
  const remote = {
    mode: 'ssh', hostId: 'runtime:demo', host: '模拟主机', workspace: 'repo::/demo',
    path: '/demo', generation: 'one'
  } as const
  const launch = vi.fn(async () => 'sent' as const)
  vi.doMock('./native-execution', () => ({
    list: async (mode: string) => mode === 'ssh' ? [remote] : [],
    agents: () => ['codex'],
    check: async () => ({ ...remote, agent: 'codex', model: 'demo-model' }),
    launch
  }))
  const button = (name: string) => screen.getByRole('button', { name })
  try {
    const { requests } = mount()
    type('仅留在池')
    fireEvent.click(button('本地电脑'))
    type('本地草稿')
    await screen.findByText('请先在工作区打开本地目录。')
    assert.ok((button('发送到原生聊天') as HTMLButtonElement).disabled)
    fireEvent.click(button('ROAN 算力池'))
    assert.equal(editor().value, '仅留在池')
    fireEvent.click(button('本地电脑'))
    assert.equal(editor().value, '本地草稿')
    fireEvent.click(button('SSH 远程主机'))
    assert.equal(editor().value, '')
    await screen.findByRole('option', { name: '模拟主机 · /demo' })
    fireEvent.change(screen.getByLabelText('主机与目录'), { target: { value: '0' } })
    fireEvent.change(screen.getByLabelText('原生聊天执行器'), { target: { value: 'codex' } })
    const confirm = await screen.findByRole('checkbox', { name: /确认项目/ })
    type('只给远端')
    enter()
    assert.equal(launch.mock.calls.length, 0)
    fireEvent.click(confirm)
    enter()
    await waitFor(() => assert.equal(getRoanUiState().panelOpen, false))
    assert.equal(launch.mock.calls.length, 1)
    assert.deepEqual(Array.from(launch.mock.calls[0]).slice(0, 3), [
      { ...remote, agent: 'codex', model: 'demo-model' }, '只给远端', false
    ])
    assert.equal(requests.length, 0)
  } finally {
    vi.doUnmock('./native-execution')
    roanUi.openPanel()
    window.localStorage.removeItem('roan.chat.location.v1.' +
      JSON.stringify([scope.expectedOwner, scope.project]))
  }
})

it('ignores obsolete SSH lists and admissions while the current host is pending', async () => {
  const first = {
    mode: 'ssh', hostId: 'runtime:first', host: '甲机', workspace: 'repo::/first',
    path: '/first', generation: 'one'
  } as const
  const second = {
    ...first, hostId: 'runtime:second', host: '乙机', workspace: 'repo::/second', path: '/second'
  } as const
  const oldList = Promise.withResolvers<unknown[]>()
  const freshList = Promise.withResolvers<unknown[]>()
  const oldCheck = Promise.withResolvers<unknown>()
  const freshCheck = Promise.withResolvers<unknown>()
  const list = vi.fn().mockReturnValueOnce(oldList.promise).mockReturnValueOnce(freshList.promise)
  const check = vi.fn().mockReturnValueOnce(oldCheck.promise).mockReturnValueOnce(freshCheck.promise)
  const agents = vi.fn(() => ['codex'])
  const launch = vi.fn(async () => 'sent' as const)
  vi.doMock('./native-execution', () => ({ list, agents, check, launch }))
  try {
    const { requests } = mount()
    fireEvent.click(screen.getByRole('button', { name: 'SSH 远程主机' }))
    type('保留到乙机')
    await waitFor(() => assert.equal(list.mock.calls.length, 1))
    const picker = screen.getByLabelText('主机与目录')
    fireEvent.click(within(picker.parentElement!).getByRole('button', { name: '刷新' }))
    await waitFor(() => assert.equal(list.mock.calls.length, 2))
    enter()
    assert.equal(requests.length, 0)
    assert.equal(launch.mock.calls.length, 0)
    await act(async () => freshList.resolve([first, second]))
    await screen.findByRole('option', { name: '乙机 · /second' })
    await act(async () => oldList.resolve([{ ...first, host: '过期主机' }]))
    assert.equal(agents.mock.calls.length, 2)
    assert.equal(screen.queryByRole('option', { name: '过期主机 · /first' }), null)
    for (const value of ['0', '1']) {
      fireEvent.change(picker, { target: { value } })
      fireEvent.change(screen.getByLabelText('原生聊天执行器'), { target: { value: 'codex' } })
    }
    assert.equal(check.mock.calls.length, 2)
    await act(async () => oldCheck.resolve({ ...first, agent: 'codex' }))
    assert.equal(screen.queryByRole('checkbox', { name: /确认项目/ }), null)
    enter()
    assert.equal(launch.mock.calls.length, 0)
    assert.equal(editor().value, '保留到乙机')
    await act(async () => freshCheck.resolve({ ...second, agent: 'codex' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /确认项目/ }))
    enter()
    await waitFor(() => assert.equal(getRoanUiState().panelOpen, false))
    assert.equal(launch.mock.calls.length, 1)
    assert.deepEqual(Array.from(launch.mock.calls[0]).slice(0, 3), [
      { ...second, agent: 'codex' }, '保留到乙机', false
    ])
    assert.equal(requests.length, 0)
  } finally {
    vi.doUnmock('./native-execution')
    roanUi.openPanel()
    window.localStorage.removeItem('roan.chat.location.v1.' +
      JSON.stringify([scope.expectedOwner, scope.project]))
  }
})
