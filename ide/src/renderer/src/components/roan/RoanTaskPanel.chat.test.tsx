// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeAll, afterEach, it, vi } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import { strict as assert } from 'node:assert'
import type {
  RoanApi,
  RoanProjectOption,
  RoanSubmitInput,
  RoanSubmitResult,
  RoanTaskDetail
} from '../../../../shared/roan/types'
import { TooltipProvider } from '../ui/tooltip'
import { taskStream, stdout, live } from './task-stream.test-fixture'
import { RoanTaskPanel } from './RoanTaskPanel'
import { draftFor, type ChatDraft } from './project-chat'
import { applyRoanAuthStatus } from './roan-auth-state'
import {
  applyRoanProjectOptions,
  getRoanProjectState,
  refreshRoanProjects,
  resetRoanProjects,
  selectRoanProject
} from './roan-project-state'
import { getRoanUiState, roanUi } from './roan-ui-state'

beforeAll(() => setRendererUiLanguage('zh'))

// Keep the native bubble, IME textarea, attachment control and send button mounted.
const originalApi = Object.getOwnPropertyDescriptor(window, 'api')

const scope = { project: 'p-123', expectedOwner: 'owner-a' }
const settings = {
  baseUrl: 'https://dispatch.invalid',
  localExecutionEnabled: false,
  pluginMarketplaceEnabled: false,
  autoUpdateEnabled: false
}

function authStatus(owner: string, role = 'member', localExecutionEnabled = false) {
  return {
    reviewOwner: owner,
    configured: true,
    baseUrl: settings.baseUrl,
    localExecutionEnabled,
    me: { name: owner, role },
    source: 'none' as const,
    keyPrefix: null
  }
}

function login(owner: string): void {
  applyRoanAuthStatus(authStatus(owner))
  roanUi.openPanel('tasks')
}

function enableNative(api: Pick<RoanApi, 'getAuthStatus'>): void {
  const admin = authStatus(scope.expectedOwner, 'admin', true)
  api.getAuthStatus = async () => admin
  act(() => applyRoanAuthStatus(admin))
}

function turn(id: string, prompt: string, parent?: string): RoanTaskDetail {
  return {
    id,
    project: scope.project,
    submitter: scope.expectedOwner,
    kind: 'run',
    title: prompt,
    prompt,
    continued_from: parent,
    status: 'succeeded',
    result: { final_text: `答复 ${id}` }
  }
}

function mountAll(
  page: RoanTaskDetail[] = [],
  older: RoanTaskDetail[] = [],
  pending?: Promise<RoanSubmitResult>
) {
  const tasks = new Map([...page, ...older].map((task) => [task.id, task]))
  const requests: RoanSubmitInput[] = []
  const uploads: Parameters<NonNullable<RoanApi['uploadChatAttachment']>>[0][] = []
  const saves: Parameters<NonNullable<RoanApi['saveChatOutput']>>[0][] = []
  const reads: string[] = []
  const submit = async (input: RoanSubmitInput): Promise<RoanSubmitResult> => {
    requests.push(input)
    if (pending && requests.length === 1) {
      return pending
    }
    const task = {
      ...turn(`sent-${tasks.size}`, input.prompt, input.continueFrom),
      project: input.project
    }
    tasks.set(task.id, task)
    // Deliberately leave the list stale. The right pane must follow the accepted ID.
    return { ok: true, task }
  }
  const projects = [{ name: scope.project, display_name: '展示名称' }, { name: 'p-456' }]
  const api = {
    getSettings: async () => ({ ...settings, lastProject: scope.project }),
    listProjects: async (): ReturnType<RoanApi['listProjects']> => ({ ok: true, projects }),
    getAuthStatus: async () => authStatus(scope.expectedOwner),
    updateSettings: async () => settings,
    listTasks: async () => ({ ok: true, tasks: page }),
    listEvents: async () => ({ ok: true, events: [] }),
    getTaskEvents: async () => ({ ok: true, events: [] }),
    getTask: async (id) => {
      reads.push(id)
      return { ok: tasks.has(id), task: tasks.get(id) }
    },
    submitTask: submit,
    uploadChatAttachment: async (input) => {
      uploads.push(input)
      return { ok: true, id: 'a_0000000000000001', draftId: ('t_' + String(1).padStart(16, '0')) }
    },
    saveChatOutput: async (input) => {
      saves.push(input)
      return { ok: true }
    }
  } satisfies Partial<RoanApi>
  Object.defineProperty(window, 'api', { configurable: true, value: { roan: api } })
  login(scope.expectedOwner)
  applyRoanProjectOptions(projects)
  const drafts = new Map<string, ChatDraft>()
  const view = render(
    <TooltipProvider>
      <RoanTaskPanel drafts={drafts} />
    </TooltipProvider>
  )
  return { ...view, api, tasks, reads, requests, uploads, saves, drafts }
}

function mount(...args: Parameters<typeof mountAll>) {
  const view = mountAll(...args)
  assert.equal(screen.queryByLabelText('项目消息'), null)
  act(() => selectRoanProject(scope.project))
  return view
}

afterEach(() => {
  cleanup()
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

function type(text: string): void {
  fireEvent.change(editor(), { target: { value: text } })
}

function enter(): void {
  fireEvent.keyDown(editor(), { key: 'Enter', code: 'Enter' })
}

function pendingEditor(): HTMLTextAreaElement {
  return screen.getByLabelText('待选项目消息')
}

function chooseNew(project: string): void {
  fireEvent.change(screen.getByLabelText('新对话项目'), { target: { value: project } })
}

const resume = '进入本项目继续对话'

const dispatchLabel = '允许使用调度工具'
const dispatchProjects: RoanProjectOption[] = [
  { name: scope.project, my_role: 'owner' },
  { name: 'p-456', my_role: 'member' }
]

it('scopes the opt-in to a supported scheduler, the current user and their project role', async () => {
  const { api, requests } = mount()
  let supported = false
  api.listProjects = async () => ({
    ok: true,
    projects: dispatchProjects,
    dispatchToolsSupported: supported
  })
  const checkbox = () => screen.queryByRole('checkbox', { name: dispatchLabel })
  try {
    await act(() => refreshRoanProjects())
    assert.equal(checkbox(), null)
    supported = true
    await act(() => refreshRoanProjects())
    assert.equal(checkbox()?.getAttribute('aria-checked'), 'false')
    fireEvent.click(checkbox()!)
    act(() => selectRoanProject('p-456'))
    assert.equal(checkbox(), null)
    act(() => applyRoanAuthStatus(authStatus(scope.expectedOwner, 'owner')))
    assert.equal(checkbox(), null)
    act(() => applyRoanAuthStatus(authStatus(scope.expectedOwner, 'admin')))
    assert.equal(checkbox()?.getAttribute('aria-checked'), 'false')
    act(() => selectRoanProject(scope.project))
    assert.equal(checkbox()?.getAttribute('aria-checked'), 'true')
    act(() => login('owner-b'))
    assert.equal(checkbox()?.getAttribute('aria-checked'), 'false')
    act(() => login(scope.expectedOwner))
    assert.equal(checkbox()?.getAttribute('aria-checked'), 'true')
    supported = false
    await act(() => refreshRoanProjects())
    assert.equal(checkbox(), null)
    type('普通消息')
    enter()
    await waitFor(() => assert.equal(requests.length, 1))
    assert.equal(requests[0].allowDispatchTools, undefined)
  } finally {
    window.localStorage.clear()
  }
})

it('locks dispatch to the first turn and retains refused drafts and the server message', async () => {
  const { api, tasks } = mount()
  api.listProjects = async () => ({
    ok: true,
    projects: dispatchProjects,
    dispatchToolsSupported: true
  })
  const submitted: RoanSubmitInput[] = []
  api.submitTask = async (input) => {
    submitted.push(input)
    if (submitted.length === 1) {
      return {
        ok: false,
        status: 403,
        errorCode: 'DISPATCH_FORBIDDEN',
        errorMsg: '项目授权已变更。'
      }
    }
    if (input.continueFrom) {
      return { ok: false, status: 409, errorCode: 'DISPATCH_SESSION', errorMsg: '请新建会话。' }
    }
    const task = { ...turn('started', input.prompt), allow_dispatch_tools: true }
    tasks.set(task.id, task)
    return { ok: true, task }
  }
  try {
    await act(() => refreshRoanProjects())
    fireEvent.click(screen.getByRole('checkbox', { name: dispatchLabel }))
    type('按模块安排工作')
    enter()
    await screen.findByText(/项目授权已变更。/)
    assert.equal(editor().value, '按模块安排工作')
    assert.equal(submitted[0].allowDispatchTools, true)
    enter()
    await screen.findByText('调度工具已开启')
    assert.equal(screen.queryByRole('checkbox', { name: dispatchLabel }), null)
    type('汇总结果')
    enter()
    await screen.findByText(/请新建会话。/)
    assert.equal(editor().value, '汇总结果')
    assert.equal(submitted[2].continueFrom, 'started')
    assert.equal(submitted[2].allowDispatchTools, undefined)
  } finally {
    window.localStorage.clear()
  }
})

it('interleaves replies with paired commands and edits while task metadata stays open', async () => {
  const run = { ...turn('leaf', '修正路线'), status: 'running', result: null }
  const { api, container } = mount([run])
  const start = { type: 'command_execution' }
  const done = { ...start, exit_code: 0 }
  const stream = taskStream(api, [
    stdout(1, { type: 'agent_message', text: '先检查路线。' }),
    stdout(2, start, 'item.started'),
    stdout(3, done),
    stdout(4, start, 'item.started'),
    stdout(5, done),
    stdout(6, { type: 'file_change', changes: [{ kind: 'update', path: 'src/map.ts' }] }),
    stdout(7, { ...start, id: 'c1', command: 'pnpm check\necho OK' }, 'item.started'),
    stdout(8, start, 'item.started'),
    live('正在检查')
  ])
  fireEvent.click(await screen.findByText('修正路线'))
  await screen.findByText('正在检查')
  const article = container.querySelector('article')!
  assert.match(
    article.textContent!,
    /先检查路线。.*运行了 2 个命令.*修改 map.ts.*pnpm check.*正在运行命令 · \d+ 秒.*正在检查/
  )
  assert.doesNotMatch(article.textContent!, /echo OK|command_execution|exit_code/)
  const more = article.querySelector('details')!
  more.open = true
  fireEvent(more, new Event('toggle'))
  await within(more).findByText('回执')
  assert.ok(within(more).getByText('leaf'))
  assert.doesNotMatch(more.textContent!, /任务说明|修正路线|事件|正在运行命令|正在写回复/)
  act(() => {
    stream.send({ type: 'event', event: stdout(9, done) })
    stream.send({ type: 'event', event: stdout(10, { ...done, id: 'c1' }) })
    stream.send({ type: 'event', event: live('正在检查路线长度') })
  })
  await screen.findByText('正在检查路线长度')
  assert.doesNotMatch(article.textContent!, /正在运行命令|正在写回复/)
  assert.equal(article.querySelectorAll('[aria-busy="true"]').length, 1)
  assert.ok(more.open)
  assert.equal(screen.queryByText('回到最新'), null)
})

it('reopens the selected continuation from a fresh snapshot and keeps the same reply through polling and replay', async () => {
  const run = { ...turn('leaf', '再检查一次', 'root'), status: 'running', result: null }
  const { api } = mount([run], [turn('root', '第一次检查')])
  const history = stdout(1, { type: 'agent_message', text: '正在核对起点。' })
  const final = stdout(2, { type: 'agent_message', text: '终点也正确。' })
  const stream = taskStream(api, [history, live('终点')], [history, final])
  act(() => roanUi.projectsReady(scope.project))
  fireEvent.click(await screen.findByText('再检查一次'))
  await screen.findByText('终点')
  const old = stream.send
  act(() => roanUi.resetAccount(true, scope.expectedOwner))
  assert.equal(screen.queryByText('终点'), null)
  act(() => roanUi.projectsReady(scope.project))
  await screen.findByText('答复 root')
  await screen.findByText('终点')
  assert.notEqual(stream.send, old)
  const read = api.getTask
  api.getTask = async () => ({ ok: false, errorCode: 'NETWORK_ERROR', task: undefined })
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
  assert.ok(screen.getByText('终点'))
  api.getTask = read
  act(() => {
    old({ type: 'event', event: live('过期预览') })
    stream.send({ type: 'unavailable' })
  })
  await screen.findByText('终点也正确。')
  act(() => {
    stream.send({ type: 'event', event: final })
    stream.send({ type: 'event', event: live('终点也') })
    stream.send({ type: 'event', event: live('复查完成。', 'm3') })
  })
  await screen.findByText('复查完成。')
  assert.equal(screen.getAllByText('正在核对起点。').length, 1)
  assert.equal(screen.getAllByText(/^终点/).length, 1)
  assert.equal(screen.queryByText('过期预览'), null)
  act(() => roanUi.selectTask(null))
})

it('keeps both roles separate from draft edits through project selection and retry', async () => {
  const { drafts, requests } = mountAll([], [], Promise.resolve({ ok: false, errorMsg: '请重试' }))
  const pending = draftFor(drafts, { ...scope, project: '' }, null, 'pool')
  const history = [
    { role: 'user', text: '检查导出' },
    { role: 'assistant', text: '已复现' },
    { role: 'user', text: '保留表头' },
    { role: 'assistant', text: '已补上' },
    { role: 'user', text: '也检查空表' }
  ] as const
  act(() => pending.stage({ history, prompt: '继续检查' }))
  assert.equal(pendingEditor().value, '继续检查')
  chooseNew(scope.project)
  const selected = draftFor(drafts, scope, null, 'pool')
  assert.equal(pending.snapshot().history, undefined)
  assert.equal(editor().value, '继续检查')
  assert.equal(requests.length, 0)
  type('补上测试')
  enter()
  await screen.findByText(/请重试/)
  assert.equal(editor().value, '补上测试')
  assert.deepEqual(selected.snapshot().history, history)
  enter()
  await screen.findByText('答复 sent-0')
  assert.equal(
    requests[0].prompt,
    '我：检查导出\n\nAI：已复现\n\n我：保留表头\n\nAI：已补上\n\n我：也检查空表\n\n补上测试'
  )
  assert.deepEqual(requests[0], requests[1])
  assert.equal(selected.snapshot().history, undefined)
  assert.equal(editor().value, '')
  type('下一轮')
  enter()
  await waitFor(() => assert.equal(requests[2]?.prompt, '下一轮'))
})

it('keeps All and the unsent message through refresh, then starts only in the chosen project', async () => {
  const { api, requests, uploads } = mountAll()
  const message = '先写草稿\n再选项目'
  assert.ok(screen.getByText('＋ 新对话'))
  fireEvent.change(pendingEditor(), { target: { value: message } })
  fireEvent.keyDown(pendingEditor(), { key: 'Enter' })
  assert.ok((screen.getByRole('button', { name: '发送' }) as HTMLButtonElement).disabled)
  assert.equal(screen.queryByText(resume), null)
  api.listProjects = async () => ({ ok: true, projects: [{ name: 'p-456' }] })
  await act(async () => {
    await refreshRoanProjects()
  })
  assert.equal(getRoanProjectState().current, '')
  assert.equal(pendingEditor().value, message)
  chooseNew('p-456')
  assert.equal(editor().value, message)
  assert.equal(requests.length + uploads.length, 0)
  enter()
  await screen.findByText('答复 sent-0')
  assert.equal(requests[0].project, 'p-456')
  assert.equal(requests[0].prompt, message)
  assert.ok(!('continueFrom' in requests[0]))
})

it('opens a verified run explicitly, keeps its parent chain and separates a new chat', async () => {
  const run = { ...turn('run', '正在执行', 'root'), status: 'running' }
  const { requests, uploads } = mountAll([run], [turn('root', '之前的对话')])
  fireEvent.click(await screen.findByText('正在执行'))
  await screen.findByText('所属项目「展示名称」')
  const input = pendingEditor()
  fireEvent.change(input, { target: { value: '保留本轮输入' } })
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
  assert.equal(pendingEditor(), input)
  assert.equal(getRoanProjectState().current, '')
  assert.equal(getRoanUiState().selectedTaskId, 'run')
  fireEvent.click(screen.getByText(resume))
  await screen.findByText('之前的对话')
  assert.equal(getRoanProjectState().current, scope.project)
  assert.equal(getRoanUiState().selectedTaskId, 'run')
  assert.equal(editor().value, '保留本轮输入')
  assert.equal(requests.length + uploads.length, 0)
  enter()
  await screen.findByText('答复 sent-2')
  assert.equal(requests[0].continueFrom, 'run')
  assert.equal(requests[0].expectedOwner, scope.expectedOwner)
  fireEvent.click(screen.getByText('＋ 新对话'))
  assert.equal(getRoanUiState().selectedTaskId, null)
  assert.equal(editor().value, '')
  assert.equal(screen.queryByText('之前的对话'), null)
})

it.each(['unlisted', 'missing', 'inbox'])(
  'never infers permission from a label or list row (%s)',
  async (scenario) => {
    const listed = turn('visible', '可浏览任务')
    const { tasks, requests } = mountAll([listed])
    tasks.set(listed.id, {
      ...listed,
      display_name: '展示名称',
      kind: scenario === 'inbox' ? 'ticket' : 'run',
      project: scenario === 'unlisted' ? '展示名称' : scenario === 'missing' ? null : scope.project
    })
    fireEvent.click(await screen.findByText('可浏览任务'))
    await screen.findByText('任务说明')
    assert.equal(screen.queryByText(resume), null)
    assert.ok((screen.getByText('继续编辑') as HTMLButtonElement).disabled)
    assert.equal(getRoanProjectState().current, '')
    fireEvent.change(pendingEditor(), { target: { value: '独立新对话' } })
    chooseNew(scope.project)
    assert.equal(getRoanUiState().selectedTaskId, null)
    assert.equal(requests.length, 0)
    enter()
    await screen.findByText('答复 sent-1')
    assert.equal(requests[0].prompt, '独立新对话')
    assert.ok(!('continueFrom' in requests[0]))
  }
)

it('does not overwrite an existing project draft or move the pending text to another account', async () => {
  const { requests } = mount()
  type('原项目草稿')
  act(() => selectRoanProject(''))
  fireEvent.change(pendingEditor(), { target: { value: '未定项目的输入' } })
  chooseNew(scope.project)
  assert.equal(editor().value, '原项目草稿')
  act(() => selectRoanProject(''))
  assert.equal(pendingEditor().value, '未定项目的输入')
  act(() => login('owner-b'))
  assert.equal(pendingEditor().value, '')
  assert.equal(requests.length, 0)
})

it('does not switch to the remembered project when a task was opened during initial loading', async () => {
  const { requests } = mountAll([turn('first', '先查看任务')])
  act(() => resetRoanProjects())
  fireEvent.click(await screen.findByText('先查看任务'))
  await screen.findByText('任务说明')
  assert.equal(screen.queryByText(resume), null)
  await act(async () => {
    await refreshRoanProjects()
  })
  assert.equal(getRoanProjectState().current, '')
  assert.equal(getRoanUiState().selectedTaskId, 'first')
  assert.ok(screen.getByText(resume))
  assert.equal(requests.length, 0)
})

it('keeps the selected task and text but removes the shortcut during a failed or revoked refresh', async () => {
  const { api, requests } = mountAll([turn('run', '可查看的记录')])
  fireEvent.click(await screen.findByText('可查看的记录'))
  await screen.findByText(resume)
  fireEvent.change(pendingEditor(), { target: { value: '先别发' } })
  const delayed = Promise.withResolvers<Awaited<ReturnType<typeof api.listProjects>>>()
  api.listProjects = () => delayed.promise
  let pending: Promise<void>
  act(() => {
    pending = refreshRoanProjects()
  })
  assert.equal(screen.queryByText(resume), null)
  assert.ok((screen.getByLabelText('新对话项目') as HTMLSelectElement).disabled)
  await act(async () => {
    delayed.reject(new Error('离线'))
    await pending
  })
  assert.equal(screen.queryByText(resume), null)
  api.listProjects = async () => ({ ok: true, projects: [{ name: 'p-456' }] })
  fireEvent.click(screen.getByText('项目权限读取失败，重试'))
  await screen.findByText('无法确认此任务的项目权限，不能续聊。')
  assert.equal(getRoanUiState().selectedTaskId, 'run')
  assert.equal(getRoanProjectState().current, '')
  assert.equal(pendingEditor().value, '先别发')
  assert.equal(requests.length, 0)
})

it('starts a new chat without inheriting a visible run even in the same project', async () => {
  const { requests } = mountAll([turn('run', '可续任务')])
  fireEvent.click(await screen.findByText('可续任务'))
  await screen.findByText(resume)
  fireEvent.change(pendingEditor(), { target: { value: '新话题' } })
  fireEvent.click(screen.getByText('＋ 新对话'))
  assert.equal(screen.queryByText(resume), null)
  assert.equal(getRoanProjectState().current, '')
  chooseNew(scope.project)
  assert.equal(editor().value, '新话题')
  assert.equal(requests.length, 0)
  enter()
  await screen.findByText('答复 sent-1')
  assert.ok(!('continueFrom' in requests[0]))
})

it.each(['task', 'account', 'project'])(
  'discards a delayed All detail after switching %s',
  async (change) => {
    const old = turn('old', '原任务')
    const other = { ...turn('other', '另一任务'), project: 'p-456' }
    const { api, requests, reads } = mountAll([old, other])
    const delayed = Promise.withResolvers<Awaited<ReturnType<typeof api.getTask>>>()
    const read = api.getTask
    api.getTask = async (id) => {
      if (id !== old.id) {
        return read(id)
      }
      reads.push(id)
      return delayed.promise
    }
    fireEvent.click(await screen.findByText('原任务'))
    await waitFor(() => assert.ok(reads.includes(old.id)))
    assert.equal(screen.queryByText(resume), null)
    if (change === 'task') {
      fireEvent.click(screen.getByText('另一任务'))
    } else if (change === 'account') {
      act(() => login('owner-b'))
    } else {
      chooseNew(other.project)
    }
    await act(async () => {
      delayed.resolve({ ok: true, task: old })
    })
    assert.equal(screen.queryByText('所属项目「展示名称」'), null)
    assert.equal(requests.length, 0)
    if (change === 'task') {
      await screen.findByText('所属项目「p-456」')
      fireEvent.click(screen.getByText(resume))
      await screen.findByText('答复 other')
      assert.equal(getRoanUiState().selectedTaskId, other.id)
    } else {
      assert.equal(screen.queryByText(resume), null)
      assert.equal(getRoanUiState().selectedTaskId, null)
    }
    assert.equal(getRoanProjectState().current, change === 'account' ? '' : other.project)
  }
)

it('sends a project-only first turn with an image and follows it without a list refresh', async () => {
  const { container, uploads, requests, tasks, reads } = mount()
  const picker = container.querySelector<HTMLInputElement>('input[type=file]')!
  const image = new File([new Uint8Array([1, 2, 3])], '示例.png', { type: 'image/png' })
  fireEvent.change(picker, { target: { files: [image] } })
  await waitFor(() => assert.equal(uploads.length, 1))
  assert.deepEqual(uploads[0], {
    draftId: undefined,
    ...scope,
    name: '示例.png',
    mime: 'image/png',
    bytes: new Uint8Array([1, 2, 3])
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
    ...scope,
    prompt: '请分析附图',
    attachments: ['a_0000000000000001'],
    idempotencyKey: requests[0].idempotencyKey
  })
  assert.equal(getRoanUiState().selectedTaskId, 'sent-0')
  const draft = '下一轮的中文草稿。'.repeat(180)
  editor().focus()
  type(draft)
  editor().setSelectionRange(7, 12)
  tasks.set('sent-0', { ...tasks.get('sent-0')!, result: { final_text: '轮询后的结果' } })
  const beforePoll = reads.length
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await screen.findByText('轮询后的结果')
  assert.ok(reads.length > beforePoll)
  assert.equal(document.activeElement, editor())
  assert.equal(editor().value, draft)
  assert.deepEqual([editor().selectionStart, editor().selectionEnd], [7, 12])
})

it('keeps the selected turn, editor and accepted messages across a stale poll and a reply', async () => {
  const task = { ...turn('leaf', '检查布局'), status: 'running', result: null }
  const { api, tasks, container } = mount([task])
  fireEvent.click(await screen.findByText('检查布局'))
  await screen.findByText('查看原任务详情与回执')
  const input = editor()
  const transcript = container.querySelector('article')!
  const viewport = transcript.parentElement!
  Object.defineProperties(viewport, { scrollHeight: { value: 1200 }, clientHeight: { value: 400 } })
  viewport.scrollTop = 180
  fireEvent.scroll(viewport)
  const file = {
    id: 'img',
    name: '图.png',
    role: 'input',
    mime: 'image/png',
    url: 'https://cdn.invalid/test.png'
  }
  const first = { id: 'one', prompt: '参考图', state: 'pending' as const, attachments: [file] }
  const second = { id: 'two', prompt: '也看深色', state: 'received' as const }
  api.submitTask = async ({ prompt }) => ({
    ok: true,
    task,
    appended: true,
    addition: prompt === first.prompt ? first : second
  })
  for (const message of [first, second]) {
    type(message.prompt)
    enter()
    await screen.findByText(message.prompt)
    assert.equal(editor(), input)
    assert.equal(input.readOnly, false)
    assert.equal(viewport.scrollTop, 180)
  }
  assert.ok(within(transcript).getByText('已送达，等待处理'))
  assert.ok(within(transcript).getByText('处理中'))
  assert.equal(getRoanUiState().selectedTaskId, 'leaf')
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
  assert.equal(container.querySelector('article'), transcript)
  assert.ok(within(transcript).getByText('参考图'))
  tasks.set('leaf', {
    ...task,
    attachments: [file],
    additions: [
      { ...first, state: 'done', reply: '已按参考图修改' },
      { ...second, state: 'failed', reason: '任务已结束' }
    ]
  })
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
  assert.equal(within(transcript).getAllByRole('img').length, 1)
  assert.equal(viewport.scrollTop, 180)
  assert.match(
    transcript.textContent!,
    /参考图.*已回复.*已按参考图修改.*也看深色.*未处理：任务已结束/
  )
  assert.equal(within(screen.getByTestId('roan-task-list')).getAllByRole('button').length, 1)
})

it('follows only the chosen fork across the page boundary, then starts independently', async () => {
  const old = turn('old', '跨页原文', 'root')
  old.attachments = [
    {
      role: 'output',
      task_id: 'old',
      id: 'output',
      status: 'ready',
      name: '结果.png',
      download_url: 'https://storage.invalid/private'
    }
  ]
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
  assert.deepEqual(
    requests.map((input) => input.continueFrom),
    ['left', 'sent-4', undefined]
  )
  assert.deepEqual(
    requests.map((input) => input.prompt),
    ['第一问', '再追问\n补充一行', '独立消息']
  )
  assert.equal(new Set(requests.map((input) => input.idempotencyKey)).size, 3)
})

it.each(['project', 'account'])(
  'isolates old details and delayed sends on %s change',
  async (change) => {
    const pending = Promise.withResolvers<RoanSubmitResult>()
    const { requests } = mount([turn('old', '原任务')], [], pending.promise)
    fireEvent.click(await screen.findByText('原任务'))
    await screen.findByText('答复 old')
    type('旧对话追问')
    enter()
    enter()
    act(() => {
      if (change === 'project') {
        selectRoanProject('p-456')
      } else {
        login('owner-b')
      }
    })
    assert.equal(screen.queryByText('答复 old'), null)
    assert.equal(editor().value, '')
    type('新的草稿')
    await act(async () => {
      pending.resolve({ ok: true, task: turn('late', '旧对话追问', 'old') })
    })
    assert.equal(getRoanUiState().selectedTaskId, null)
    assert.equal(editor().value, '新的草稿')
    assert.deepEqual(
      requests.map((t) => t.prompt),
      ['旧对话追问']
    )
    enter()
    await waitFor(() => assert.equal(requests.length, 2))
    assert.ok(requests[1].idempotencyKey)
    assert.deepEqual(requests[1], {
      expectedOwner: change === 'account' ? 'owner-b' : scope.expectedOwner,
      project: change === 'project' ? 'p-456' : scope.project,
      prompt: '新的草稿',
      idempotencyKey: requests[1].idempotencyKey
    })
  }
)

it.each(['local', 'ssh'])(
  'ignores a saved %s location while moving a member draft into a project',
  async (mode) => {
    const key = `roan.chat.location.v1.${JSON.stringify([scope.expectedOwner, scope.project])}`
    window.localStorage.setItem(key, mode)
    try {
      const { requests } = mountAll()
      act(() => applyRoanAuthStatus(authStatus(scope.expectedOwner, 'member', true)))
      fireEvent.change(pendingEditor(), { target: { value: '交给调度中心' } })
      chooseNew(scope.project)
      assert.ok(!screen.queryByText('本地电脑'))
      assert.ok(!screen.queryByText('SSH 远程主机'))
      assert.ok(!screen.queryByLabelText('发送到原生聊天'))
      assert.ok(screen.getByText('ROAN 算力池'))
      assert.equal(editor().value, '交给调度中心')
      enter()
      await screen.findByText('答复 sent-0')
      assert.deepEqual(
        requests.map((r) => r.prompt),
        ['交给调度中心']
      )
    } finally {
      window.localStorage.removeItem(key)
    }
  }
)

it('drops native controls on revocation without transferring the native draft to the pool', async () => {
  const key = `roan.chat.location.v1.${JSON.stringify([scope.expectedOwner, scope.project])}`
  vi.doMock('./native-execution', () => ({ list: async () => [] }))
  try {
    const { api, requests } = mount()
    act(() => applyRoanAuthStatus(authStatus(scope.expectedOwner, 'admin')))
    assert.ok(!screen.queryByText('本地电脑'))
    enableNative(api)
    type('池草稿')
    fireEvent.click(screen.getByRole('button', { name: '本地电脑' }))
    await act(() => vi.dynamicImportSettled())
    await screen.findByText('没有可用于对话的本地目录。请选择「ROAN 算力池」继续。')
    type('本机草稿')
    act(() => applyRoanAuthStatus(authStatus(scope.expectedOwner, 'member')))
    assert.ok(!screen.queryByLabelText('发送到原生聊天'))
    assert.equal(editor().value, '池草稿')
    assert.equal(requests.length, 0)
    enableNative(api)
    assert.equal(editor().value, '池草稿')
  } finally {
    vi.doUnmock('./native-execution')
    window.localStorage.removeItem(key)
  }
})

it('keeps drafts separate and opens only the confirmed native target without a pool request', async () => {
  const remote = {
    mode: 'ssh',
    hostId: 'runtime:demo',
    host: '模拟主机',
    workspace: 'repo::/demo',
    path: '/demo',
    generation: 'one'
  } as const
  const launch = vi.fn(async () => 'sent' as const)
  vi.doMock('./native-execution', () => ({
    list: async (mode: string) => (mode === 'ssh' ? [remote] : []),
    agents: () => ['codex'],
    check: async () => ({ ...remote, agent: 'codex', model: 'demo-model' }),
    launch
  }))
  const button = (name: string) => screen.getByRole('button', { name })
  try {
    const { api, requests } = mount()
    enableNative(api)
    type('仅留在池')
    fireEvent.click(button('本地电脑'))
    type('本地草稿')
    await act(() => vi.dynamicImportSettled())
    await screen.findByText('没有可用于对话的本地目录。请选择「ROAN 算力池」继续。')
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
    assert.ok(screen.getByText(/执行主机.*模拟主机/))
    assert.ok(screen.getByText(/模型渠道.*远端/))
    assert.ok(screen.getByText(/额度归属.*远端/))
    type('只给远端')
    enter()
    assert.equal(launch.mock.calls.length, 0)
    fireEvent.click(confirm)
    enter()
    await waitFor(() => assert.equal(getRoanUiState().panelOpen, false))
    assert.equal(launch.mock.calls.length, 1)
    assert.deepEqual(Array.from(launch.mock.calls[0]).slice(0, 3), [
      { ...remote, agent: 'codex', model: 'demo-model' },
      '只给远端',
      false
    ])
    assert.equal(requests.length, 0)
  } finally {
    vi.doUnmock('./native-execution')
    roanUi.openPanel()
    window.localStorage.removeItem(
      `roan.chat.location.v1.${JSON.stringify([scope.expectedOwner, scope.project])}`
    )
  }
})

it('ignores obsolete SSH lists and admissions while the current host is pending', async () => {
  const first = {
    mode: 'ssh',
    hostId: 'runtime:first',
    host: '甲机',
    workspace: 'repo::/first',
    path: '/first',
    generation: 'one'
  } as const
  const second = {
    ...first,
    hostId: 'runtime:second',
    host: '乙机',
    workspace: 'repo::/second',
    path: '/second'
  } as const
  const oldList = Promise.withResolvers<unknown[]>()
  const freshList = Promise.withResolvers<unknown[]>()
  const oldCheck = Promise.withResolvers<unknown>()
  const freshCheck = Promise.withResolvers<unknown>()
  const list = vi.fn().mockReturnValueOnce(oldList.promise).mockReturnValueOnce(freshList.promise)
  const check = vi
    .fn()
    .mockReturnValueOnce(oldCheck.promise)
    .mockReturnValueOnce(freshCheck.promise)
  const agents = vi.fn(() => ['codex'])
  const launch = vi.fn(async () => 'sent' as const)
  vi.doMock('./native-execution', () => ({ list, agents, check, launch }))
  try {
    const { api, requests } = mount()
    enableNative(api)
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
      { ...second, agent: 'codex' },
      '保留到乙机',
      false
    ])
    assert.equal(requests.length, 0)
  } finally {
    vi.doUnmock('./native-execution')
    roanUi.openPanel()
    window.localStorage.removeItem(
      `roan.chat.location.v1.${JSON.stringify([scope.expectedOwner, scope.project])}`
    )
  }
})

it('starts an opted-in administrator in pool mode even after saving an SSH preference', () => {
  const key = `roan.chat.location.v1.${JSON.stringify([scope.expectedOwner, scope.project])}`
  window.localStorage.setItem(key, 'ssh')
  try {
    const { api } = mount()
    enableNative(api)
    fireEvent.click(screen.getByRole('button', { name: /新对话/ }))
    assert.equal(
      screen.getByRole('button', { name: 'ROAN 算力池' }).getAttribute('aria-pressed'),
      'true'
    )
    assert.ok(screen.getByLabelText('项目消息'))
  } finally {
    window.localStorage.removeItem(key)
  }
})
