import { strict as assert } from 'node:assert'
import { it } from 'vitest'
import { mergeAdditions } from './project-chat-additions'
import {
  ChatDraft,
  chatHeads,
  loadParents,
  matchesScope,
  sendOnEnter,
  type ChatApi
} from './project-chat'

const scope = { expectedOwner: 'owner-A', project: 'project-A' }
const run = (id: string, parent?: string) => ({
  project: scope.project,
  kind: 'run',
  status: 'queued',
  id,
  continued_from: parent
})
const current = (): boolean => true

it('shows one head per branch and reads only the selected path across page boundaries', async () => {
  const rows = [
    run('left', 'base'),
    run('right', 'base'),
    run('base', 'older'),
    run('other'),
    { ...run('mail', 'left'), kind: 'inbox' },
    { ...run('foreign', 'right'), project: 'B' }
  ]
  const heads = chatHeads(rows, scope.project)
  assert.deepEqual(
    heads.map((row) => row.id),
    ['left', 'right', 'other']
  )
  assert.equal(heads[0].visibleTurns, undefined)
  assert.equal(heads[2].visibleTurns, 1)
  const ancestors = await loadParents(
    rows[0],
    async (id) => (id === 'older' ? run(id) : rows.find((t) => t.id === id)),
    current
  )
  assert.deepEqual(
    ancestors.map((row) => row.id),
    ['older', 'base']
  )
})

it('fails closed on foreign, missing, inbox, cyclic and stale parents', async () => {
  const leaf = run('child', 'base')
  for (const row of [
    undefined,
    run('unexpected'),
    run('base', 'child'),
    { ...run('base'), kind: 'inbox' },
    { ...run('base'), project: 'B' }
  ]) {
    await assert.rejects(loadParents(leaf, async () => row, current))
  }
  let live = true
  await assert.rejects(
    loadParents(
      leaf,
      async () => {
        live = false
        return run('base')
      },
      () => live
    )
  )
})

it('locks immediately, preserves rejected drafts and retries the same logical request', async () => {
  const draft = new ChatDraft(scope, null)
  draft.edit('  原文\nEnglish')
  const requests: Parameters<ChatApi['submitTask']>[0][] = []
  const api: ChatApi = {
    submitTask: async (input) => {
      requests.push(input)
      if (requests.length === 1) {
        throw new Error('offline')
      }
      return { ok: true, task: run('one') }
    }
  }
  await Promise.all([draft.send(api, () => 'first'), draft.send(api, () => 'second')])
  assert.equal(requests.length, 1)
  assert.equal(draft.snapshot().text, '  原文\nEnglish')
  assert.equal((await draft.send(api, () => 'retry'))?.id, 'one')
  assert.deepEqual(requests[0], { ...scope, prompt: '  原文\nEnglish', idempotencyKey: 'first' })
  assert.deepEqual(requests[0], requests[1])
  assert.equal(draft.snapshot().text, '')
})

it('rejects mismatched acceptance without clearing the draft or leaking to a new account', async () => {
  const draft = new ChatDraft(scope, 'one')
  draft.edit('下一轮')
  const other = new ChatDraft({ ...scope, expectedOwner: 'owner-B' }, 'one')
  const response = Promise.withResolvers<Awaited<ReturnType<ChatApi['submitTask']>>>()
  const pending = draft.send({ submitTask: () => response.promise }, () => 'key')
  draft.edit('ignored while locked')
  response.resolve({ ok: true, task: { ...run('two', 'one'), project: 'B' } })
  assert.equal(await pending, undefined)
  assert.equal(draft.snapshot().text, '下一轮')
  assert.equal(other.snapshot().text, '')
})

it('serializes a single draft, blocks partial sends and sends only remaining IDs to the leaf', async () => {
  const draft = new ChatDraft(scope, 'leaf')
  draft.edit('继续')
  const ids: (string | undefined)[] = []
  const requests: Parameters<ChatApi['submitTask']>[0][] = []
  const api: ChatApi = {
    uploadChatAttachment: async (input) => {
      ids.push(input.draftId)
      await Promise.resolve()
      if (ids.length === 2) {
        return { ok: false, errorMsg: 'https://invalid.example/private' }
      }
      return { ok: true, id: input.name, draftId: 'same' }
    },
    removeChatAttachment: async (input) => ({
      ok: input.id === 'a' && input.expectedOwner === 'owner-A'
    }),
    submitTask: async (input) => {
      requests.push(input)
      return { ok: true, task: run('next', 'leaf') }
    }
  }
  await draft.upload(
    api,
    ['a', 'b'].map((name) => new File(['data'], name)),
    current
  )
  assert.doesNotMatch(draft.snapshot().error, /https/)
  await draft.send(api, () => 'blocked')
  assert.equal(requests.length, 0)
  await draft.upload(api, [], current)
  assert.deepEqual(ids, [undefined, 'same', 'same'])
  await draft.remove(api, draft.snapshot().items[0])
  await draft.send(api, () => 'key')
  assert.deepEqual(requests, [
    {
      ...scope,
      prompt: '继续',
      continueFrom: 'leaf',
      appendIfActive: true,
      attachments: ['b'],
      idempotencyKey: 'key'
    }
  ])
})

it('retries an append with its image and key, then sends a fresh message to the same leaf', async () => {
  const draft = new ChatDraft(scope, 'active')
  const requests: Parameters<ChatApi['submitTask']>[0][] = []
  const api: ChatApi = {
    uploadChatAttachment: async () => ({ ok: true, id: 'photo', draftId: 'image-draft' }),
    submitTask: async (input) => {
      requests.push(input)
      if (requests.length === 1) {
        throw new Error('lost response')
      }
      return {
        ok: true,
        appended: true,
        task: { ...run('active', 'root'), status: 'running', prompt: '原消息' },
        addition: {
          id: requests.length,
          prompt: input.prompt,
          state: 'pending',
          attachments: input.attachments
        }
      }
    }
  }
  draft.edit('对照这张图')
  await draft.upload(api, [new File(['png'], '图.png', { type: 'image/png' })], current)
  assert.equal(await draft.send(api, () => 'one'), undefined)
  const first = await draft.send(api, () => 'retry')
  assert.equal(first?.id, 'active')
  assert.equal(first?.prompt, '原消息')
  assert.equal(first?.addition?.prompt, '对照这张图')
  assert.equal(draft.snapshot().items.length, 0)
  draft.edit('再检查深色')
  const second = await draft.send(api, () => 'two')
  assert.equal(second?.addition?.id, 3)
  const base = { ...scope, continueFrom: 'active', appendIfActive: true }
  assert.deepEqual(requests[0], {
    ...base,
    prompt: '对照这张图',
    idempotencyKey: 'one',
    attachments: ['photo']
  })
  assert.deepEqual(requests[1], requests[0])
  assert.deepEqual(requests[2], { ...base, prompt: '再检查深色', idempotencyKey: 'two' })
})

it('requires a valid addition to the selected run, or a new child for both legacy and explicit false', async () => {
  const addition = { id: 'a1', prompt: '继续', state: 'pending' as const }
  for (const appended of [undefined, false]) {
    const draft = new ChatDraft(scope, 'active')
    draft.edit('继续')
    for (const bad of [
      { task: run('active'), appended: true },
      { task: run('other'), appended: true, addition },
      { task: run('active', 'active'), appended },
      { task: { ...run('active'), project: 'B' }, appended: true, addition }
    ]) {
      assert.equal(
        await draft.send({ submitTask: async () => ({ ok: true, ...bad }) }, () => 'key'),
        undefined
      )
      assert.equal(draft.snapshot().text, '继续')
    }
    const next = await draft.send(
      {
        submitTask: async () => ({
          ok: true,
          appended,
          task: run('next', 'active')
        })
      },
      () => 'key'
    )
    assert.equal(next?.id, 'next')
    assert.equal(draft.snapshot().text, '')
  }
})

it('deduplicates retries and keeps the newest state and reply in chronological order', () => {
  const first = {
    id: '1',
    state: 'pending' as const,
    prompt: 'a',
    created_at: '2026-12-22T12:34:01Z'
  }
  const second = { ...first, id: '2', prompt: 'b', created_at: '2026-12-22T12:34:02Z' }
  const done = { ...first, state: 'done' as const, reply: '收到' }
  const progress = { ...second, state: 'received' as const }
  const messages = mergeAdditions([second, first], [done, progress])
  assert.deepEqual(mergeAdditions(messages, [first, second]), [done, progress])
})

it('uses the order of a full snapshot without timestamps and keeps newer local messages', () => {
  const first = { id: 1, state: 'pending' as const, prompt: 'a' }
  const second = { ...first, id: 2, prompt: 'b' }
  assert.deepEqual(mergeAdditions([second], [first, second]), [first, second])
  assert.deepEqual(mergeAdditions([first, second], [first]), [first, second])
  assert.deepEqual(mergeAdditions([first], [second]), [first, second])
})

it('stops an upload batch on scope change and keeps pending files unsent', async () => {
  const draft = new ChatDraft(scope, null)
  let live = true
  let count = 0
  await draft.upload(
    {
      submitTask: async () => ({ ok: false }),
      uploadChatAttachment: async () => {
        count++
        live = false
        return { ok: true, draftId: 'draft', id: 'first' }
      }
    },
    [new File([], 'one'), new File([], 'two')],
    () => live
  )
  assert.equal(count, 1)
  assert.equal(draft.snapshot().items[1].id, undefined)
})

it('distinguishes a send gesture from IME confirmation, repeat and newline', () => {
  const enter = { key: 'Enter', keyCode: 13, shiftKey: false, isComposing: false, repeat: false }
  assert.ok(sendOnEnter(enter))
  for (const override of [
    { shiftKey: true },
    { isComposing: true },
    { keyCode: 229 },
    { repeat: true }
  ]) {
    assert.equal(sendOnEnter({ ...enter, ...override }), false)
  }
})

it('only follows an accepted task in the same owner, project and selected thread', () => {
  assert.ok(matchesScope(scope, 'owner-A', 'project-A', null, null))
  assert.equal(matchesScope(scope, 'owner-B', 'project-A', null, null), false)
  assert.equal(matchesScope(scope, 'owner-A', 'project-B', null, null), false)
  assert.equal(matchesScope(scope, 'owner-A', 'project-A', 'next', 'leaf'), false)
  assert.equal(matchesScope(scope, undefined, 'project-A', null, null), false)
})

it('rejects the entire mixed selection before reading any file and preserves the pending retry key', async () => {
  const draft = new ChatDraft(scope, 'parent')
  draft.edit('请核对附图')
  const uploaded: Parameters<NonNullable<ChatApi['uploadChatAttachment']>>[0][] = []
  const requests: Parameters<ChatApi['submitTask']>[0][] = []
  const api: ChatApi = {
    submitTask: async (input) => {
      requests.push(input)
      return { ok: false }
    },
    uploadChatAttachment: async (input) => {
      uploaded.push(input)
      return { ok: true, draftId: 'd', id: 'photo' }
    }
  }
  await draft.upload(api, [new File(['png'], '图.png', { type: 'image/png' })], current)
  await draft.send(api, () => 'first')
  const original = draft.snapshot()
  let reads = 0
  const small = new File(['ok'], 'small.txt')
  const large = new File([], 'large.bin')
  Object.defineProperty(large, 'size', { value: 256 * 1024 * 1024 + 1 })
  for (const file of [small, large]) {
    file.arrayBuffer = async () => {
      reads++
      return new ArrayBuffer(2)
    }
  }
  await draft.upload(api, [small, large], current)
  assert.equal(reads, 0)
  assert.deepEqual(uploaded, [
    {
      ...scope,
      name: '图.png',
      mime: 'image/png',
      bytes: new TextEncoder().encode('png'),
      draftId: undefined
    }
  ])
  assert.equal(draft.snapshot().items, original.items)
  assert.equal(draft.snapshot().text, original.text)
  assert.match(draft.snapshot().error, /256 MiB/)
  await draft.send(api, () => 'second')
  assert.deepEqual(requests[1], requests[0])
  assert.deepEqual(requests[1].attachments, ['photo'])
})

it('counts pending and uploaded files together, and reuses capacity after removal', async () => {
  const draft = new ChatDraft(scope, null)
  const ids: (string | undefined)[] = []
  const api: ChatApi = {
    submitTask: async () => ({ ok: false }),
    uploadChatAttachment: async (input) => {
      ids.push(input.draftId)
      if (ids.length === 20) {
        return { ok: false }
      }
      return { ok: true, draftId: 'd', id: input.name }
    },
    removeChatAttachment: async () => ({ ok: true })
  }
  await draft.upload(
    api,
    Array.from({ length: 20 }, (_, i) => new File(['x'], String(i))),
    current
  )
  const extra = new File(['y'], 'extra')
  let reads = 0
  extra.arrayBuffer = async () => {
    reads++
    return new ArrayBuffer(1)
  }
  await draft.upload(api, [extra], current)
  assert.equal(ids.length, 20)
  assert.equal(reads, 0)
  assert.match(draft.snapshot().error, /20/)
  await draft.upload(api, [], current)
  await draft.upload(api, [extra], current)
  assert.equal(reads, 0)
  await draft.remove(api, draft.snapshot().items[0])
  await draft.upload(api, [extra], current)
  assert.equal(reads, 1)
  assert.equal(draft.snapshot().items.length, 20)
  assert.equal(draft.snapshot().items.at(-1)?.id, 'extra')
  assert.deepEqual(ids, [undefined, ...Array(21).fill('d')])
})

it('uploads the other files when one fails, new files first, and keeps the draft and reasons', async () => {
  const draft = new ChatDraft(scope, null)
  draft.edit('草稿')
  const calls: string[] = []
  let down = true
  const api: ChatApi = {
    submitTask: async () => ({ ok: false }),
    uploadChatAttachment: async (input) => {
      calls.push(input.name)
      if (input.name === 'throws') {
        throw new Error('https://invalid.example/private')
      }
      if (down && input.name === 'bad') {
        return { ok: false, errorMsg: '附件存储连接异常，请稍后重试' }
      }
      return { ok: true, draftId: 'd', id: input.name }
    }
  }
  const named = (name: string) => new File(['x'], name)
  await draft.upload(api, ['bad', 'throws', 'good'].map(named), current)
  assert.deepEqual(calls, ['bad', 'throws', 'good'])
  let state = draft.snapshot()
  assert.deepEqual(
    state.items.map((item) => item.id),
    [undefined, undefined, 'good']
  )
  assert.ok(state.items[0].file && state.items[1].file)
  assert.match(state.error, /bad: 附件存储连接异常，请稍后重试\nthrows$/)
  assert.doesNotMatch(state.error, /https/)
  assert.equal(state.text, '草稿')
  assert.equal(state.busy, '')
  calls.length = 0
  down = false
  await draft.upload(api, [named('new')], current)
  assert.deepEqual(calls, ['new', 'bad', 'throws'])
  state = draft.snapshot()
  assert.deepEqual(
    state.items.map((item) => item.name),
    ['bad', 'throws', 'good', 'new']
  )
  assert.deepEqual(
    state.items.map((item) => item.id),
    ['bad', undefined, 'good', 'new']
  )
})

it('rechecks the bytes and scope after reading, before crossing IPC', async () => {
  for (const scenario of ['changed', 'switched']) {
    const draft = new ChatDraft(scope, null)
    const file = new File(['a'], '图.png', { type: 'image/png' })
    let calls = 0
    let live = true
    file.arrayBuffer = async () => {
      live = scenario !== 'switched'
      return new ArrayBuffer(live ? 2 : 1)
    }
    await draft.upload(
      {
        submitTask: async () => ({ ok: false }),
        uploadChatAttachment: async () => {
          calls++
          return { ok: true, id: 'x', draftId: 'd' }
        }
      },
      [file],
      () => live
    )
    assert.equal(calls, 0)
    assert.equal(draft.snapshot().items[0].id, undefined)
    assert.ok(draft.snapshot().error)
  }
})

it('keeps a refused continuation and sends it once on the same conversation after a top-up', async () => {
  const draft = new ChatDraft(scope, 'first')
  draft.edit('  再补一份英文版。\n')
  const errorMsg = '额度已用完。总额度 $50.00（官方计价），请联系管理员增加额度。'
  const requests: Parameters<ChatApi['submitTask']>[0][] = []
  const api: ChatApi = {
    submitTask: async (input) => {
      requests.push(input)
      return requests.length === 1
        ? { ok: false, status: 402, errorCode: 'MEMBER_QUOTA_EXHAUSTED', errorMsg }
        : { ok: true, task: run('next', 'first') }
    }
  }
  assert.equal(await draft.send(api, () => 'one'), undefined)
  assert.equal(requests.length, 1)
  assert.equal(draft.snapshot().quotaRefusal, errorMsg)
  assert.equal(draft.snapshot().text, '  再补一份英文版。\n')
  assert.equal((await draft.send(api, () => 'two'))?.id, 'next')
  assert.deepEqual(
    requests.map((r) => [r.continueFrom, r.idempotencyKey]),
    [
      ['first', 'one'],
      ['first', 'two']
    ]
  )
  assert.equal(requests[1].prompt, requests[0].prompt)
  assert.equal(draft.snapshot().quotaRefusal, undefined)
  assert.equal(draft.snapshot().text, '')
})
