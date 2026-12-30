// Node 24, from the patched repository: node --test ide/scripts/d19-f1-turn.test.mjs
// Resolve the IDE's extensionless TypeScript imports without Electron or a package install.
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { test } from 'node:test'

const fixtures = new Map([
  ['./roan-settings', `
    export const readRoanSettings = () => ({})
    export const resolveRoanBaseUrl = () => 'https://example.invalid'
  `],
  ['./roan-keychain', `
    export const loadRoanKey = async () => ({ key: 'fixture', email: 'a@example.invalid' })
    export const redactKey = () => ''
  `]
])
const hooks = registerHooks({
  resolve(specifier, context, next) {
    if (fixtures.has(specifier)) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(fixtures.get(specifier)) }
    }
    if (specifier.startsWith('.') && !specifier.endsWith('.ts')) specifier += '.ts'
    return next(specifier, context)
  }
})
const { ChatDraft } = await import('../src/renderer/src/components/roan/project-chat.ts')
const { submitTask, currentReviewOwner } = await import('../src/main/roan/roan-client.ts')
const { rememberAttachment } = await import('../src/main/roan/roan-chat-drafts.ts')
hooks.deregister()

const scope = { expectedOwner: await currentReviewOwner(), project: 'studio' }
const input = '  仅本次输入\n第二行  '
const access = {
  getAuthStatus: async () => ({ configured: true, me: {}, reviewOwner: scope.expectedOwner }),
  listProjects: async () => ({ ok: true, projects: [{ name: 'studio' }] })
}
const current = () => true
const copy = (source, target, api = access, live = current) =>
  source.copyInputTo(target, api, p => p.name, live)
const denied = { ok: false, status: 404, errorCode: 'NOT_FOUND' }

async function rejected(result = denied, parent = 'parent') {
  const draft = new ChatDraft(scope, parent)
  draft.edit(input)
  await draft.send({ submitTask: async () => result }, () => 'old')
  assert.equal(draft.snapshot().text, input)
  return draft
}

test('REST NOT_FOUND on a private turn preserves attachments and only explicit fresh sends omit the parent', async t => {
  const requests = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, 'https://example.invalid/v1/tasks')
    assert.equal(init.method, 'POST')
    const body = JSON.parse(init.body)
    requests.push(body)
    return body.continue_from
      ? Response.json({ error_code: 'NOT_FOUND' }, { status: 404 })
      : Response.json({ project: 'studio', id: 'new', kind: 'run' }, { status: 201 })
  })
  const source = new ChatDraft(scope, 'parent')
  const target = new ChatDraft(scope, null)
  const id = 'a_0000000000000001'
  const draftId = ('t_' + String(1).padStart(16, '0'))
  rememberAttachment(id, draftId, {
    owner: scope.expectedOwner, project: scope.project, baseUrl: 'https://example.invalid'
  })
  source.edit(input)
  await source.upload({ uploadChatAttachment: async () => ({ ok: true, id, draftId }) },
    [new File(['data'], 'a.txt')], current)
  await source.send({ submitTask }, () => 'original')
  assert.equal(source.snapshot().blockedTurn, true)
  assert.equal(target.snapshot().text, '')
  assert.equal(requests.length, 1)
  const files = source.snapshot().items
  assert.equal(await copy(source, target), true)
  assert.equal(requests.length, 1)
  assert.equal(source.snapshot().text, input)
  assert.equal(source.snapshot().items, files)
  assert.equal(target.snapshot().copied, 'withoutFiles')
  assert.deepEqual(target.snapshot().items, [])
  assert.equal(target.snapshot().text, input)
  assert.equal((await target.send({ submitTask }, () => 'fresh')).id, 'new')
  const body = { prompt: input, project: 'studio', client: 'desktop', client_app: 'ROAN IDE', source: 'api' }
  assert.deepEqual(requests[0], { ...body, attachments: [id], continue_from: 'parent', idempotency_key: 'original' })
  assert.deepEqual(requests[1], { ...body, idempotency_key: 'fresh' })
  await source.send({ submitTask }, () => 'wrong')
  assert.deepEqual(requests[2], requests[0])
  assert.equal(target.snapshot().copied, undefined)
})

test('owner mismatch fails locally and nested project denial is not a turn error', async t => {
  const fetch = t.mock.method(globalThis, 'fetch', async () =>
    Response.json({ detail: { error_code: 'PROJECT_FORBIDDEN' } }, { status: 403 }))
  const changed = await submitTask({ ...scope, prompt: input, expectedOwner: 'other' })
  assert.equal(changed.errorCode, 'ROAN_ACCOUNT_CHANGED')
  const unknown = await submitTask({ ...scope, prompt: input, expectedOwner: '' })
  assert.equal(unknown.errorCode, 'ROAN_ACCOUNT_UNVERIFIED')
  assert.equal(fetch.mock.callCount(), 0)
  const failure = await submitTask({ ...scope, prompt: input, continueFrom: 'parent' })
  assert.equal(failure.status, 403)
  assert.equal(failure.errorCode, 'PROJECT_FORBIDDEN')
  const errors = new Set()
  for (const result of [changed, unknown, failure, { ok: false, status: 403 }, { ok: false, status: 404 }]) {
    const source = await rejected(result)
    errors.add(source.snapshot().error)
    assert.equal(await copy(source, new ChatDraft(scope, null)), false)
  }
  assert.equal(errors.size, 5)
})

test('plain 404/403, new sends, ambiguous results and unrelated denials never enable copying', async () => {
  for (const [status, errorCode, parent = 'parent'] of [
    [404, 'NOT_FOUND', null], [404, 'UNKNOWN_PROJECT'], [404, 'HTTP_404'], [403, 'PRIVATE_ATTACHMENT'],
    [403, 'NOT_FOUND'], [401, 'UNAUTHORIZED'], [400, 'PROJECT_MISMATCH'], [409, 'IDEMPOTENCY_KEY_TAKEN'],
    [503, 'NOT_FOUND'], [0, 'NETWORK_ERROR']
  ]) {
    const source = await rejected({ ok: false, status, errorCode, errorMsg: 'unsafe' }, parent)
    assert.doesNotMatch(source.snapshot().error, /unsafe|重新登录/)
    assert.equal(await copy(source, new ChatDraft(scope, null)), false)
  }
  const source = await rejected()
  await source.send({ submitTask: async () => { throw Error() } }, () => 'retry')
  assert.equal(await copy(source, new ChatDraft(scope, null)), false)
  assert.equal(source.snapshot().text, input)
})

test('stale identity, revoked projects and read failures do not expose the draft', async () => {
  for (const override of [
    { getAuthStatus: async () => ({ configured: true, me: {}, reviewOwner: 'other' }) },
    { getAuthStatus: async () => ({ configured: true, me: null }) },
    { listProjects: async () => ({ ok: false, projects: [{ name: 'studio' }] }) },
    { listProjects: async () => ({ ok: false, errorCode: 'PROJECT_FORBIDDEN' }) },
    { listProjects: async () => ({ ok: true, projects: [{ name: 'lab' }] }) },
    { listProjects: async () => { throw Error() } }
  ]) {
    const source = await rejected()
    const target = new ChatDraft(scope, null)
    assert.equal(await copy(source, target, { ...access, ...override }), false)
    assert.equal(target.snapshot().text, '')
    assert.equal(source.snapshot().text, input)
    assert.equal(source.snapshot().busy, '')
  }
})

test('rejects cross-owner, cross-project, non-root and occupied destinations without merging', async () => {
  const source = await rejected()
  const occupied = new ChatDraft(scope, null)
  occupied.edit('existing')
  const pending = new ChatDraft(scope, null)
  await pending.upload({}, [new File([], 'pending')], current)
  for (const target of [
    new ChatDraft({ ...scope, expectedOwner: 'other' }, null),
    new ChatDraft({ ...scope, project: 'lab' }, null),
    new ChatDraft(scope, 'other'), occupied, pending
  ]) {
    const before = target.snapshot()
    assert.equal(await copy(source, target), false)
    assert.equal(target.snapshot(), before)
    assert.equal(source.snapshot().text, input)
  }
})

test('in-flight checks serialize clicks and recheck selection and destination after awaits', async () => {
  for (const change of ['selection', 'destination']) {
    const source = await rejected()
    const target = new ChatDraft(scope, null)
    const gate = Promise.withResolvers()
    let live = true
    const copying = copy(source, target, { ...access, listProjects: () => gate.promise }, () => live)
    await Promise.resolve()
    assert.equal(await copy(source, target), false)
    source.edit('locked')
    if (change === 'selection') live = false
    else target.edit('other input')
    gate.resolve(await access.listProjects())
    assert.equal(await copying, false)
    assert.equal(source.snapshot().text, input)
    assert.equal(target.snapshot().text, live ? 'other input' : '')
  }
})

test('a busy root cannot take text even before any files or responses arrive', async () => {
  const source = await rejected()
  const target = new ChatDraft(scope, null)
  const gate = Promise.withResolvers()
  const pending = target.upload({ uploadChatAttachment: () => gate.promise }, [new File([], 'upload')], current)
  const before = target.snapshot()
  assert.ok(before.busy)
  assert.equal(await copy(source, target), false)
  assert.equal(target.snapshot().text, '')
  gate.resolve({ ok: true, id: 'first', draftId: 'root' })
  await pending
  assert.equal(await copy(source, target), false)
  assert.equal(target.snapshot().items[0].id, 'first')
})

test('only current text survives edits, even with pending files, and a fresh retry keeps its own key', async () => {
  const source = await rejected({ ok: false, status: 409, errorCode: 'SESSION_CLOSED' })
  const target = new ChatDraft(scope, null)
  source.edit('edited')
  await source.upload({}, [new File([], 'pending')], current)
  assert.equal(await copy(source, target), true)
  assert.ok(source.snapshot().items[0].file)
  const requests = []
  const api = { submitTask: async body => { requests.push(body); throw Error() } }
  await target.send(api, () => 'fresh')
  assert.equal(target.snapshot().copied, undefined)
  await target.send(api, () => 'wrong')
  assert.deepEqual(requests, Array(2).fill({ ...scope, prompt: 'edited', idempotencyKey: 'fresh' }))
})
