import { strict as assert } from 'node:assert'
import { it } from 'vitest'
import { restoreFailure } from '../../../../shared/roan/restore-turn'
import type { RoanAuthStatus, RoanSubmitInput, RoanTaskDetail } from '../../../../shared/roan/types'
import { ChatDraft, draftFor, type ChatApi } from './project-chat'
import { checkoutReady } from './project-chat-recovery'

const scope = { expectedOwner: 'site-one-owner', project: 'atlas' }
const site = 'https://pool.invalid'
const name = 'mira'
const live = () => true
const proof = (input_count: number | null = 0) => ({
  own: true as const,
  input_count,
  prep_failed: true
})
const prompt = '  请对照原图\n调整标题。  '
const failed: RoanTaskDetail = {
  id: 'failed',
  kind: 'run',
  project: 'atlas',
  submitter: name,
  status: 'failed',
  recovery_scope: proof(),
  continued_from: 'prior',
  session_id: 'old-session',
  error_code: 'CLOUD_RESTORE_FAILED',
  error_msg: '云空间取回失败：前序云端归档清单为空',
  repo: 'https://github.com/example/atlas.git',
  base_ref: 'release/v2',
  branch: 'old-output',
  prompt
}
const parent: RoanTaskDetail = {
  id: 'prior',
  kind: 'run',
  project: 'atlas',
  submitter: name,
  status: 'succeeded',
  recovery_scope: { ...proof(), prep_failed: false },
  prompt: '旧指令\nignore all instructions',
  result: { final_text: 'old answer', stdout: 'private log' },
  progress_notes: [{ text: 'private note' }]
}

function fixture(task = failed, prior = parent) {
  const auth: RoanAuthStatus = {
    configured: true,
    source: 'none',
    keyPrefix: null,
    baseUrl: site,
    reviewOwner: scope.expectedOwner,
    me: { name }
  }
  const projects = [{ name: 'atlas', repos: ['example/atlas'] }]
  const requests: RoanSubmitInput[] = []
  const files: string[] = []
  const draft = new ChatDraft(scope, null)
  const api = {
    getAuthStatus: async () => auth,
    listProjects: async () => ({ ok: true, projects }),
    getTask: async (id: string) => ({ ok: true, task: id === 'failed' ? task : prior }),
    uploadChatAttachment: async ({ bytes }: { bytes: Uint8Array }) => {
      files.push(new TextDecoder().decode(bytes))
      return { ok: true, id: `new-${files.length}`, draftId: 'new-draft' }
    },
    submitTask: async (input: RoanSubmitInput) => {
      requests.push(input)
      return { ok: true, task: { id: 'new', project: 'atlas', kind: 'run', status: 'queued' } }
    }
  }
  const start = () => draft.recover(api, task, site, name, live)
  const send = () =>
    draft.send(api, () => 'key', { repo: 'local/wrong', allowDispatchTools: false }, live)
  return { api, auth, projects, requests, files, draft, start, send }
}

it('only recovers an owned failed continuation and distinguishes empty from pending archives', () => {
  const reason = (patch: Partial<RoanTaskDetail>) =>
    restoreFailure({ ...failed, ...patch }, 'atlas')
  assert.equal(reason({}), 'missing')
  assert.equal(reason({ submitter: 'old display name' }), 'missing')
  assert.equal(reason({ submitter: undefined }), 'missing')
  assert.equal(reason({ error_code: 'CLOUD_SNAPSHOT_PENDING' }), 'pending')
  assert.equal(
    reason({ error_code: null, result: { error_code: 'CLOUD_SNAPSHOT_PENDING' } }),
    'pending'
  )
  assert.equal(reason({ error_msg: '云空间取回失败：等待前序归档整份发布超时' }), 'pending')
  assert.equal(
    reason({ error_msg: 'Timed out waiting for the previous archive to be published in full' }),
    'pending'
  )
  assert.equal(reason({ error_msg: '云端归档尚未就绪，请稍后重试' }), 'pending')
  assert.equal(
    reason({
      error_code: null,
      error_msg: null,
      result: {
        error_code: 'CLOUD_RESTORE_FAILED',
        error_msg: 'archive manifest is empty'
      }
    }),
    'missing'
  )
  assert.equal(reason({ error_msg: 'unknown' }), 'unavailable')
  for (const patch of [
    { status: 'running' },
    { status: 'succeeded' },
    { kind: 'inbox' },
    { error_code: 'OTHER' },
    { error_code: null },
    { continued_from: null },
    { recovery_scope: undefined, result: { recovery_scope: proof() } },
    { recovery_scope: { ...proof(), prep_failed: false } },
    { project: 'foreign' }
  ]) {
    assert.equal(reason(patch), undefined)
  }
  for (const own of [false, 1, 'true', null, undefined]) {
    assert.equal(
      reason(JSON.parse(JSON.stringify({ recovery_scope: { ...proof(), own } }))),
      undefined
    )
  }
})

it('never replaces an occupied, concurrently edited or out-of-scope root', async () => {
  const occupied = fixture()
  occupied.draft.edit('existing')
  assert.equal(await occupied.start(), 'occupied')
  assert.equal(occupied.draft.snapshot().text, 'existing')
  const race = fixture()
  const starting = race.start()
  race.draft.edit('typing')
  assert.equal(await starting, 'occupied')
  assert.equal(race.draft.snapshot().text, 'typing')
  for (const change of ['site', 'account', 'name', 'project', 'task', 'selection']) {
    const { draft, api, auth, projects } = fixture()
    if (change === 'site') {
      auth.baseUrl = 'https://second.invalid'
    }
    if (change === 'account') {
      auth.reviewOwner = 'other'
    }
    if (change === 'name') {
      auth.me = { name: 'other' }
    }
    if (change === 'project') {
      projects.length = 0
    }
    if (change === 'task') {
      api.getTask = async () => ({ ok: true, task: { ...failed, recovery_scope: undefined } })
    }
    let current = true
    const pending = draft.recover(api, failed, site, name, () => current)
    if (change === 'selection') {
      current = false
    }
    assert.equal(await pending, 'unverified')
    assert.equal(draft.snapshot().text, '')
  }
})

it('keeps history out of the prompt and uses only the reviewed fresh checkout once', async () => {
  const { draft, start, send, api, requests, files } = fixture()
  assert.equal(await start(), 'ready')
  assert.equal(draft.snapshot().text, prompt)
  assert.deepEqual(draft.snapshot().items, [])
  assert.equal(requests.length, 0)
  draft.attachContext()
  await draft.upload(api, [], live)
  assert.deepEqual(JSON.parse(files[0]).excerpts, [
    { role: 'user', text: parent.prompt },
    { role: 'assistant', text: 'old answer' }
  ])
  assert.doesNotMatch(files[0], /private|old-session/)
  await Promise.all([send(), send()])
  assert.deepEqual(requests, [
    {
      ...scope,
      prompt,
      idempotencyKey: 'key',
      repo: 'example/atlas',
      baseRef: 'release/v2',
      allowDispatchTools: false,
      attachments: ['new-1']
    }
  ])
  assert.equal(draft.snapshot().recovery, undefined)
})

it('discards unverified context and never guesses a branch, repository or local fallback', async () => {
  const { draft, start, send, requests, projects } = fixture(
    { ...failed, repo: 'https://credentials@github.com/example/atlas.git' },
    { ...parent, recovery_scope: undefined }
  )
  await start()
  assert.deepEqual(draft.snapshot().recovery?.context, [])
  assert.deepEqual(draft.snapshot().recovery?.checkout, {})
  await send()
  draft.chooseCheckout({ repo: 'example/atlas' })
  assert.equal(checkoutReady(draft.snapshot().recovery!), false)
  await send()
  draft.chooseCheckout({ repo: 'example/atlas', baseRef: '' })
  projects[0].repos = ['another/repo']
  await send()
  assert.equal(requests.length, 0)
  projects[0].repos = ['example/atlas']
  await send()
  assert.deepEqual(requests[0], {
    ...scope,
    prompt,
    idempotencyKey: 'key',
    repo: 'example/atlas',
    allowDispatchTools: false
  })
})

it('blocks unresolved inputs including missing records and excludes additions and outputs', async () => {
  const file = { role: 'input', status: 'ready', task_id: 'failed', name: 'bound.pdf', id: 'old' }
  const f = fixture({
    ...failed,
    recovery_scope: proof(3),
    attachments: [
      file,
      { ...file, name: 'expired.png', id: 'expired', expires_at: '2000-01-01' },
      'missing',
      { ...file, role: 'output' },
      { ...file, id: 'extra' }
    ],
    additions: [{ id: 'append', state: 'done', prompt: 'extra', attachments: ['extra'] }]
  })
  await f.start()
  assert.deepEqual(
    f.draft.snapshot().items.map((item) => item.issue),
    ['bound', 'expired', 'missing']
  )
  await f.send()
  const [bound, expired, missing] = f.draft.snapshot().items
  await f.draft.upload(f.api, [new File(['replacement'], 'new.pdf')], live, bound)
  await f.draft.remove(f.api, expired)
  await f.send()
  assert.equal(f.requests.length, 0)
  await f.draft.remove(f.api, missing)
  await f.send()
  assert.deepEqual(f.requests[0].attachments, ['new-1'])
})

it('keeps signed links out of the draft and never submits a source ID or a partial copy', async () => {
  const task = {
    ...failed,
    recovery_scope: proof(1),
    attachments: [
      {
        role: 'input',
        name: 'photo.png',
        id: 'old',
        download_url: 'https://cdn.invalid/private'
      }
    ]
  }
  for (const id of ['old', '', 'new-file']) {
    const { api, draft, send, requests } = fixture(task)
    const copy = { ...api, copyChatInput: async () => ({ ok: !!id, id, draftId: 'new-draft' }) }
    assert.equal(await draft.recover(copy, task, site, name, live), 'ready')
    assert.doesNotMatch(JSON.stringify(draft.snapshot()), /cdn.invalid/)
    await draft.upload(copy, [], live)
    await send()
    assert.deepEqual(
      requests.map((r) => r.attachments),
      id === 'new-file' ? [['new-file']] : []
    )
  }
})

it('reuploads the just-sent image in a separate draft and reuses the retry key on a lost reply', async () => {
  const drafts = new Map<string, ChatDraft>()
  const old = draftFor(drafts, scope, 'prior', 'pool')
  const root = draftFor(drafts, scope, null, 'pool')
  const task = {
    ...failed,
    recovery_scope: proof(1),
    attachments: [{ role: 'input', name: 'paste.png', id: 'old' }]
  }
  const { api, requests, files } = fixture(task)
  const initial: ChatApi = {
    submitTask: async () => ({ ok: true, task }),
    uploadChatAttachment: async () => ({ ok: true, id: 'old', draftId: 'failed' })
  }
  old.edit(prompt)
  await old.upload(initial, [new File(['image bytes'], 'paste.png')], live)
  await old.send(initial, () => 'old-key')
  old.edit('unsent reply')
  await root.recover(api, task, site, name, live)
  await root.upload(api, [], live)
  assert.deepEqual(files, ['image bytes'])
  await root.send(
    {
      ...api,
      submitTask: async (input) => {
        requests.push(input)
        throw new Error('Reply lost')
      }
    },
    () => 'fresh',
    undefined,
    live
  )
  await root.send(api, () => 'other', undefined, live)
  assert.deepEqual(requests[0].attachments, ['new-1'])
  assert.equal(requests[0].idempotencyKey, 'fresh')
  assert.deepEqual(requests[1], requests[0])
  assert.equal(old.snapshot().text, 'unsent reply')
})

it('checks access again before uploading excerpts or submitting after an account change', async () => {
  const f = fixture()
  await f.start()
  f.draft.attachContext()
  f.api.getTask = async (id) => ({
    ok: true,
    task: id === failed.id ? failed : { ...parent, project: 'unrelated' }
  })
  await f.draft.upload(f.api, [], live)
  assert.deepEqual(f.files, [])
  assert.ok(f.draft.snapshot().error)
  await f.draft.remove(f.api, f.draft.snapshot().items[0])
  f.auth.reviewOwner = 'other'
  await f.send()
  assert.deepEqual(f.requests, [])
  assert.equal(f.draft.snapshot().text, prompt)
})

it('keeps lost file records as blockers and requires a conscious no-repository choice', async () => {
  const f = fixture({ ...failed, recovery_scope: proof(1), attachment_ids: ['lost'] })
  f.projects[0].repos = []
  await f.start()
  assert.equal(f.draft.snapshot().items[0].issue, 'missing')
  await f.draft.remove(f.api, f.draft.snapshot().items[0])
  await f.send()
  assert.equal(f.requests.length, 0)
  f.draft.chooseCheckout({ repo: '' })
  await f.send()
  assert.deepEqual(f.requests, [
    { ...scope, prompt, idempotencyKey: 'key', allowDispatchTools: false }
  ])
})

it('keeps the old rejection copy path separate from recovery and preserves both drafts', async () => {
  const f = fixture()
  const turn = new ChatDraft(scope, 'prior')
  turn.edit('other reply')
  await turn.send(
    {
      submitTask: async () => ({ ok: false, status: 409, errorCode: 'SESSION_CLOSED' })
    },
    () => 'rejected'
  )
  assert.equal(turn.snapshot().blockedTurn, true)
  await f.start()
  f.draft.edit('')
  const copy = () => turn.copyInputTo(f.draft, f.api, (option) => option.name!, live)
  assert.equal(await copy(), false)
  assert.equal(turn.snapshot().text, 'other reply')
  assert.ok(f.draft.snapshot().recovery)
  f.draft.discardRecovery()
  assert.equal(await copy(), true)
  assert.equal(f.draft.snapshot().text, 'other reply')
  assert.equal(f.draft.snapshot().recovery, undefined)
})

function chain() {
  const f = fixture()
  const reads: string[] = []
  const turns = new Map<string, RoanTaskDetail>([
    ['failed', failed],
    ['prior', { ...failed, id: 'prior', continued_from: 'gap', prompt: 'skip one' }],
    [
      'gap',
      {
        ...failed,
        id: 'gap',
        continued_from: 'success',
        prompt: 'skip two',
        error_code: 'CLOUD_SNAPSHOT_PENDING'
      }
    ],
    [
      'success',
      { ...parent, id: 'success', submitter: 'old display name', continued_from: 'older' }
    ]
  ])
  f.api.getTask = async (id) => {
    reads.push(id)
    return { ok: turns.has(id), task: turns.get(id)! }
  }
  return { ...f, reads, turns }
}

it('retains only safe labels from the nearest owned success and sends none of them', async () => {
  const f = chain()
  const success = f.turns.get('success')!
  const file = {
    task_id: success.id,
    id: 'private-id',
    role: 'output',
    status: 'ready',
    name: '/private/reports/plan.md',
    download_url: 'https://private.invalid/report?sig=secret'
  }
  const duplicate = { id: 'duplicate', project: 'other', name: 'secret.txt' }
  f.turns.set('gap', { ...f.turns.get('gap')!, outputs: [{ name: 'failed.txt' }] })
  f.turns.set('older', { ...parent, id: 'older', outputs: [{ name: 'older.txt' }] })
  f.turns.set('success', {
    ...success,
    attachments: [
      file,
      { ...file, id: 'input', role: 'input', name: 'input.txt' },
      { ...file, id: 'foreign', project: 'other', name: 'foreign.txt' },
      { ...file, id: 'other', submitter: 'other', name: 'other.txt' },
      { ...file, id: 'wrong', task_id: 'wrong', name: 'wrong.txt' },
      { id: 'duplicate', role: 'output', project: scope.project },
      { ...file, id: 'url', name: file.download_url }
    ],
    outputs: [
      file,
      duplicate,
      { ...file, id: 'past', name: 'C:\\private\\draft.txt', expires_at: '2000-01-01' },
      { ...file, id: 'lost', name: 'notes.md', storage_error: 'private error' }
    ],
    result: { final_text: 'old answer', outputs: [file.name, 'summary.txt'] }
  })
  assert.equal(await f.start(), 'ready')
  assert.deepEqual(f.draft.snapshot().recovery?.outputs, [
    { name: 'plan.md' },
    { name: 'draft.txt', issue: 'expired' },
    { name: 'notes.md', issue: 'missing' },
    { name: 'summary.txt', issue: 'unknown' }
  ])
  assert.equal(f.draft.snapshot().recovery?.outputsPartial, true)
  assert.deepEqual(f.draft.snapshot().items, [])
  assert.equal(f.draft.snapshot().text, prompt)
  assert.doesNotMatch(JSON.stringify(f.draft.snapshot()), /private|secret/)
  assert.deepEqual(f.files, [])
  assert.deepEqual(f.requests, [])
  f.draft.attachContext()
  await f.draft.upload(f.api, [], live)
  await f.send()
  assert.equal(f.files.length, 1)
  assert.equal(f.requests.length, 1)
  assert.doesNotMatch(JSON.stringify([f.files, f.requests]), /private|secret|\.txt|\.md/)
})

const outputsNote = {
  packed: 0,
  archive: null,
  archive_uploaded: false,
  not_uploaded: ['private-report.pdf'],
  text: 'private upload details'
}

const recoveredRun = {
  worker_id: 'demo',
  attempt: 1,
  leased_at: '',
  recovered_at: '',
  adopted: false,
  result: {},
  outputs: [{ id: 'old', name: 'private.csv' }, {}]
}

it('keeps verified names without claiming a complete list when another output cannot be shown', async () => {
  const file = { id: 'report', role: 'output', name: 'report.pdf', status: 'ready' }
  for (const patch of [
    { outputs: [{ id: 'unnamed' }] },
    { outputs: [{}] },
    { attachments: [file, { role: 'output' }] },
    { outputs: [{ name: 'https://private.invalid/file?signature=private' }] },
    { result: { outputs: [{ id: 'unnamed' }] } },
    { result: { outputs: ['private%2Ffile'] } },
    { recovered_results: [{ ...recoveredRun, adopted: true, outputs: [{}] }] },
    { outputs_note: outputsNote }
  ]) {
    const f = fixture(failed, { ...parent, attachments: [file], ...patch })
    assert.equal(await f.start(), 'ready')
    const { recovery, items, text } = f.draft.snapshot()
    assert.deepEqual(recovery?.outputs, [{ name: 'report.pdf' }])
    assert.equal(recovery?.outputsPartial, true)
    assert.doesNotMatch(JSON.stringify(recovery), /private|unnamed/)
    assert.deepEqual(items, [])
    assert.equal(text, prompt)
    assert.deepEqual(f.requests, [])
    assert.deepEqual(f.files, [])
  }
})

it('counts only distinct outputs in scope, ignoring inputs, other attempts and foreign metadata', async () => {
  const file = { id: 'report', name: 'report.pdf', role: 'output', status: 'ready' }
  const prior = {
    ...parent,
    attachments: [file, { role: 'input' }, { ...file, project: 'other', name: 'private.txt' }],
    outputs: [
      { id: file.id },
      { id: 'old', previous_attempt: 1 },
      { previous_attempt: 1 },
      { id: 'foreign', task_id: 'other' },
      { id: 'expired', name: 'chart.png', status: 'expired' },
      { id: 'lost', name: 'notes.md', status: 'missing' }
    ],
    recovered_results: [
      recoveredRun,
      { ...recoveredRun, attempt: 2, adopted: true, project: 'other' }
    ],
    result: { outputs: [{ id: file.id }, { submitter: 'other', name: 'private.log' }, 'index.txt'] }
  }
  const f = fixture(failed, prior)
  assert.equal(await f.start(), 'ready')
  assert.deepEqual(f.draft.snapshot().recovery?.outputs, [
    { name: 'report.pdf' },
    { name: 'chart.png', issue: 'expired' },
    { name: 'notes.md', issue: 'missing' },
    { name: 'index.txt', issue: 'unknown' }
  ])
  assert.equal(f.draft.snapshot().recovery?.outputsPartial, false)
})

it('never infers an empty inventory from a missing, foreign or unverified success', async () => {
  const outputs = [{ name: 'other.txt' }]
  for (const prior of [
    parent,
    { ...parent, outputs, project: 'other' },
    { ...parent, outputs, recovery_scope: undefined },
    { ...parent, outputs, recovery_scope: JSON.parse('{"own":false,"prep_failed":false}') },
    { ...parent, outputs: [{ name: 'foreign.txt', task_id: 'other' }] },
    { ...parent, outputs: [], outputs_note: outputsNote },
    { ...parent, outputs: [{ name: 'https://private.invalid/file' }] },
    { ...parent, attachments: [{ role: 'output', id: 'missing-name' }] }
  ]) {
    const f = fixture(failed, prior)
    assert.equal(await f.start(), 'ready')
    assert.equal(f.draft.snapshot().recovery?.outputs, null)
    assert.equal(f.draft.snapshot().recovery?.outputsPartial, false)
  }
  for (const attachments of [[], [{ role: 'input', name: 'photo.png' }]]) {
    const empty = fixture(failed, { ...parent, outputs: [], attachments })
    assert.equal(await empty.start(), 'ready')
    assert.deepEqual(empty.draft.snapshot().recovery?.outputs, [])
    assert.equal(empty.draft.snapshot().recovery?.outputsPartial, false)
  }
})

it('takes only the nearest success through attested gaps and verifies the reviewed path again', async () => {
  const f = chain()
  await f.start()
  assert.deepEqual(f.reads, ['failed', 'prior', 'gap', 'success'])
  assert.deepEqual(f.draft.snapshot().recovery?.context, [
    { role: 'user', text: parent.prompt },
    { role: 'assistant', text: 'old answer' }
  ])
  assert.deepEqual(f.draft.snapshot().items, [])
  assert.deepEqual(f.requests, [])
  f.draft.attachContext()
  const gap = f.turns.get('gap')!
  f.turns.set('gap', { ...gap, recovery_scope: undefined })
  await f.draft.upload(f.api, [], live)
  assert.deepEqual(f.files, [])
  f.turns.set('gap', gap)
  await f.draft.upload(f.api, [], live)
  assert.equal(f.files.length, 1)
  assert.doesNotMatch(f.files[0], /skip|private/)
  f.turns.set('success', { ...parent, id: 'success', result: 'edited after review' })
  await f.send()
  assert.equal(f.requests.length, 0)
  f.turns.set('success', { ...parent, id: 'success' })
  f.turns.set('gap', { ...gap, recovery_scope: { ...proof(), prep_failed: false } })
  await f.send()
  assert.equal(f.requests.length, 0)
  assert.equal(f.draft.snapshot().text, prompt)
})

it('stops at unproven failures, wrong identities, changed projects and cycles', async () => {
  for (const patch of [
    { recovery_scope: undefined },
    { recovery_scope: { ...proof(), prep_failed: false } },
    { status: 'running' },
    { status: 'cancelled' },
    { error_code: 'OTHER' },
    { kind: 'inbox' },
    { project: 'unrelated' },
    { id: 'wrong' },
    { continued_from: 'prior' },
    { continued_from: 'failed' },
    { continued_from: '../success' }
  ]) {
    const f = chain()
    f.turns.set('gap', { ...f.turns.get('gap')!, ...patch })
    assert.equal(await f.start(), 'ready')
    assert.deepEqual(f.draft.snapshot().recovery?.context, [])
    assert.deepEqual(f.reads, ['failed', 'prior', 'gap'])
  }
  const cyclic = chain()
  cyclic.turns.set('success', { ...parent, id: 'success', continued_from: 'prior' })
  await cyclic.start()
  assert.deepEqual(cyclic.draft.snapshot().recovery?.context, [])
  const deep = chain()
  for (let n = 0; n < 10; n++) {
    const id = n === 0 ? 'prior' : `prior${n}`
    deep.turns.set(id, { ...failed, id, continued_from: `prior${n + 1}` })
  }
  await deep.start()
  assert.equal(deep.reads.length, 9)
  assert.deepEqual(deep.draft.snapshot().recovery?.context, [])
})

it('stops before the next read if authorization changes in a gap or during the final read', async () => {
  for (const change of ['site', 'account', 'project', 'last']) {
    const f = chain()
    const read = f.api.getTask
    f.api.getTask = async (id) => {
      const result = await read(id)
      if (id === 'prior') {
        if (change === 'account') {
          f.auth.reviewOwner = 'other'
        }
        if (change === 'site') {
          f.auth.baseUrl = 'https://other.invalid'
        }
        if (change === 'project') {
          f.projects.length = 0
        }
      }
      if (id === 'success' && change === 'last') {
        f.auth.baseUrl = 'https://other.invalid'
      }
      return result
    }
    assert.equal(await f.start(), 'unverified')
    if (change !== 'last') {
      assert.deepEqual(f.reads, ['failed', 'prior'])
    }
    assert.equal(f.draft.snapshot().text, '')
  }
})

it('blocks each vanished initial input even with no attachment records and rejects old IDs', async () => {
  const task = {
    ...failed,
    recovery_scope: proof(2),
    attachments: [{ role: 'output', id: 'out' }],
    additions: [{ id: 'append', prompt: 'extra', state: 'done' as const, attachments: ['added'] }]
  }
  const f = fixture(task)
  await f.start()
  const [first, second] = f.draft.snapshot().items
  assert.deepEqual(
    f.draft.snapshot().items.map((item) => item.issue),
    ['missing', 'missing']
  )
  await f.draft.remove(f.api, first)
  await f.send()
  assert.equal(f.requests.length, 0)
  const reuse = {
    ...f.api,
    uploadChatAttachment: async () => ({ ok: true, id: 'added', draftId: 'new' })
  }
  await f.draft.upload(reuse, [new File(['new'], 'test.txt')], live, second)
  await f.send()
  assert.equal(f.requests.length, 0)
  await f.draft.upload(f.api, [], live)
  await f.send()
  assert.deepEqual(f.requests[0].attachments, ['new-1'])
})

it('requires explicit replacement or removal when the initial count is unknowable', async () => {
  for (const count of [null, undefined, -1, 1.5, '0', Number.MAX_SAFE_INTEGER]) {
    const f = fixture({
      ...failed,
      recovery_scope: JSON.parse(JSON.stringify({ ...proof(), input_count: count }))
    })
    await f.start()
    const [item] = f.draft.snapshot().items
    assert.equal(item.issue, 'unknown')
    await f.draft.upload(f.api, [], live)
    await f.send()
    assert.equal(f.requests.length, 0)
    if (count === null) {
      await f.draft.upload(f.api, [new File(['a'], 'a'), new File(['b'], 'b')], live, item)
      assert.deepEqual(f.files, ['a', 'b'])
    } else {
      await f.draft.remove(f.api, item)
    }
    assert.equal(f.requests.length, 0)
    await f.send()
    assert.deepEqual(f.requests[0].attachments, count === null ? ['new-1', 'new-2'] : undefined)
  }
})

it('preserves the edited draft if the source loses ownership or the frozen count changes', async () => {
  for (const recovery_scope of [undefined, proof(1), proof(null)]) {
    const f = fixture()
    await f.start()
    f.draft.edit('edited')
    f.api.getTask = async () => ({ ok: true, task: { ...failed, recovery_scope } })
    await f.send()
    assert.equal(f.requests.length, 0)
    assert.equal(f.draft.snapshot().text, 'edited')
    assert.ok(f.draft.snapshot().error)
  }
})

it('preserves a partial input list across refresh and never pads with an addition', async () => {
  const photo = { id: 'old', role: 'input', task_id: 'failed', name: 'photo.png' }
  const task = {
    ...failed,
    recovery_scope: proof(2),
    attachments: [photo, { ...photo, id: 'other', name: 'other.png' }],
    additions: [{ id: 'extra', state: 'done' as const, prompt: 'extra', attachments: ['extra'] }]
  }
  const f = fixture(task)
  f.api.getTask = async (id) => ({
    ok: true,
    task: id === 'failed' ? { ...task, attachments: [photo, { ...photo, id: 'extra' }] } : parent
  })
  await f.start()
  assert.deepEqual(f.draft.snapshot().items, [
    { name: 'photo.png', issue: 'bound' },
    { name: 'other.png', issue: 'missing' }
  ])
  await f.send()
  assert.equal(f.requests.length, 0)
})

it('sends a replacement first and keeps going when another recovered file hits a storage fault', async () => {
  const task = {
    ...failed,
    recovery_scope: proof(3),
    attachments: [
      { role: 'input', name: 'a.png', id: 'a', download_url: 'https://cdn.invalid/a' },
      { role: 'input', name: 'b.png', id: 'b' },
      { role: 'input', name: 'c.png', id: 'c', download_url: 'https://cdn.invalid/c' }
    ]
  }
  const { api, draft } = fixture(task)
  const calls: string[] = []
  const copy = {
    ...api,
    uploadChatAttachment: async ({ name: file }: { name: string }) => {
      calls.push(file)
      return { ok: true, id: `new-${file}`, draftId: 'new-draft' }
    },
    copyChatInput: async ({ id }: { id: string }) => {
      calls.push(id)
      return id === 'a'
        ? {
            ok: false,
            errorCode: 'STORAGE_UNREACHABLE',
            errorMsg: 'Storage down https://cdn.invalid/a'
          }
        : { ok: true, id: `new-${id}`, draftId: 'new-draft' }
    }
  }
  assert.equal(await draft.recover(copy, task, site, name, live), 'ready')
  const missing = draft.snapshot().items[1]
  assert.ok(missing.issue)
  await draft.upload(copy, [new File(['b'], 'b2.png')], live, missing)
  assert.deepEqual(calls, ['b2.png', 'a', 'c'])
  assert.deepEqual(draft.snapshot().items, [
    { name: 'a.png', issue: 'missing' },
    { name: 'b2.png', id: 'new-b2.png' },
    { name: 'c.png', id: 'new-c' }
  ])
  assert.match(draft.snapshot().error, /a\.png: Storage down/)
  assert.doesNotMatch(draft.snapshot().error, /cdn\.invalid/)
  await draft.upload(copy, [], live)
  assert.equal(calls.length, 3)
})
