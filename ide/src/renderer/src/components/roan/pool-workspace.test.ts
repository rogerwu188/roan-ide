import { describe, expect, it } from 'vitest'
import {
  currentRepository,
  matchPoolProject,
  poolEntryProject,
  poolRepository,
  projectBaseRef,
  repositoryBaseRef,
  repositoryName,
  workspaceRepository
} from './pool-workspace'
import { ChatDraft, draftFor, stagePoolEntry, type ChatApi } from './project-chat'
import { getRoanUiState, roanUi } from './roan-ui-state'

const atlas = { name: 'atlas', repos: ['demo/website', 'demo/atlas'] }
const local = { ok: true, remoteUrl: 'git@github.com:DEMO/atlas.git', branch: 'feature/maps' }
const scope = { project: 'atlas', expectedOwner: 'demo' }

describe('project chat dispatch', () => {
  it('requires a unique remote match and preserves the declared clone address', () => {
    expect(matchPoolProject([atlas], local)).toBe(atlas)
    expect(poolRepository(atlas, local)).toMatchObject({
      repo: 'demo/atlas',
      baseRef: 'feature/maps'
    })
    expect(poolRepository(atlas).repo).toBe('')
    expect(
      poolRepository({ name: 'docs', repos: ['demo/docs'], default_branch: 'release' }, local)
    ).toMatchObject({ repo: 'demo/docs', baseRef: 'release' })
    expect(
      matchPoolProject(
        [atlas, { name: 'other', repos: ['https://github.com/demo/atlas.git'] }],
        local
      )
    ).toBeUndefined()
    expect(
      matchPoolProject([atlas], { ...local, remoteUrl: 'https://git.example.org/demo/atlas.git' })
    ).toBeUndefined()
    expect(matchPoolProject([atlas], { ok: true })).toBeUndefined()
    expect(
      poolRepository({ name: 'docs', repos: ['demo/docs'], default_branch: 'release' })
    ).toMatchObject({ repo: 'demo/docs', baseRef: 'release' })
  })

  it('starts from the branch the project chose, not the one checked out here', () => {
    const inbox = { ...local, branch: 'project-inbox' }
    const project = { ...atlas, default_base_ref: 'release' }
    expect(poolRepository(project, inbox)).toMatchObject({
      repo: 'demo/atlas',
      baseRef: 'release'
    })
    expect(poolRepository({ ...atlas, default_base_ref: '' }, inbox).baseRef).toBe('project-inbox')
    const single = { name: 'docs', default_repo: 'demo/docs', default_base_ref: 'release' }
    expect(
      poolRepository({ ...single, repos: ['demo/docs'], default_branch: 'main' }).baseRef
    ).toBe('release')
    expect(projectBaseRef(single, 'https://github.com/demo/docs.git')).toBe('release')
    // A repository the project does not own keeps its own branch.
    expect(projectBaseRef(project, 'other/site')).toBe('')
    expect(projectBaseRef(project, '')).toBe('')
  })

  it('never fills in or lists the workspace repository unless the project links it', () => {
    const empty = { repos: [], repo: '', baseRef: '', local: '' }
    expect(poolRepository({ name: 'fresh' }, local)).toEqual(empty)
    expect(poolRepository({ name: 'fresh', repos: [] }, local)).toEqual(empty)
    expect(poolRepository({ name: 'site', repos: ['demo/web', 'demo/api'] }, local)).toEqual({
      ...empty,
      repos: ['demo/web', 'demo/api']
    })
    expect(repositoryName(workspaceRepository(local))).toBe('DEMO/atlas')
    expect(repositoryName('https://git.example.org/team/app/maps.git')).toBe('team/app/maps')
    // An address with an account in it is not offered either.
    expect(
      workspaceRepository({ ok: true, remoteUrl: 'https://user:secret@example.org/demo/atlas.git' })
    ).toBe('')
  })

  it('reads the repository and branch again after switching projects', () => {
    const picked = { project: 'atlas', repo: 'demo/website', baseRef: 'old-branch' }
    expect(currentRepository(poolRepository(atlas, local), 'atlas', picked)).toBe(picked)
    const other = { name: 'other', repos: ['demo/website'], default_branch: 'release' }
    expect(currentRepository(poolRepository(other, local), 'other', picked)).toMatchObject({
      repo: 'demo/website',
      baseRef: 'release'
    })
    expect(currentRepository(poolRepository({ name: 'fresh' }, local), 'fresh', picked)).toEqual(
      expect.objectContaining({ repo: '', baseRef: '' })
    )
    // The workspace branch belongs to the workspace repository only.
    expect(repositoryBaseRef(atlas, local, 'demo/atlas')).toBe('feature/maps')
    expect(repositoryBaseRef(atlas, local, 'demo/website')).toBe('')
  })

  it('keeps the current project unless the entry names a workspace', () => {
    const projects = [atlas, { name: 'fresh' }]
    const state = { projects, current: 'fresh', last: 'fresh' }
    expect(poolEntryProject({}, state, local)).toBe('fresh')
    expect(poolEntryProject({ startup: true }, state, local)).toBe('fresh')
    expect(poolEntryProject({ worktreeId: 'w' }, state, local)).toBe('atlas')
    expect(poolEntryProject({ worktreeId: 'w' }, state, null)).toBe('fresh')
    expect(poolEntryProject({ worktreeId: 'w' }, state, { ok: true })).toBe('')
    const none = { ...state, current: '' }
    expect(poolEntryProject({}, none, local)).toBe('atlas')
    expect(poolEntryProject({}, none, null)).toBe('fresh')
    expect(poolEntryProject({}, { ...none, last: 'deleted' }, null)).toBe('')
    // Two projects share the repository: stay in the one already open.
    const shared = [atlas, { name: 'copy', repos: ['demo/atlas'] }]
    expect(
      poolEntryProject({ worktreeId: 'w' }, { projects: shared, current: 'copy', last: '' }, local)
    ).toBe('copy')
  })

  it('scopes a transferred file and the first checkout to a new root, then continues the accepted leaf', async () => {
    const drafts = new Map<string, ChatDraft>()
    draftFor(drafts, scope, null, 'pool').edit('earlier draft')
    const file = new File(['log'], 'incident.txt')
    stagePoolEntry(drafts, scope, { prompt: 'previous conversation\n\nresume', files: [file] })
    const initial = draftFor(drafts, scope, null, 'pool')
    expect(
      draftFor(drafts, { ...scope, expectedOwner: 'other' }, null, 'pool').snapshot().items
    ).toEqual([])
    const received: Parameters<ChatApi['submitTask']>[0][] = []
    const api: ChatApi = {
      uploadChatAttachment: async ({ bytes }) => {
        expect(new TextDecoder().decode(bytes)).toBe('log')
        return { ok: true, id: 'file-1', draftId: 'draft-1' }
      },
      submitTask: async (input) => {
        received.push(input)
        return {
          ok: true,
          task: {
            project: 'atlas',
            id: `turn-${received.length}`,
            kind: 'run',
            status: 'queued',
            continued_from: input.continueFrom
          }
        }
      }
    }
    await initial.upload(api, [], () => true)
    const { repo, baseRef } = poolRepository(atlas, local)
    const root = await initial.send(api, () => 'first', { repo, baseRef })
    expect(root?.id).toBe('turn-1')
    expect(draftFor(drafts, scope, null, 'pool').snapshot().text).toBe('earlier draft')
    const next = new ChatDraft(scope, 'turn-1')
    next.edit('second')
    await next.send(api, () => 'next', { repo: 'other/repo' })
    expect(received).toEqual([
      {
        ...scope,
        prompt: 'previous conversation\n\nresume',
        attachments: ['file-1'],
        repo: 'demo/atlas',
        baseRef: 'feature/maps',
        idempotencyKey: 'first'
      },
      {
        ...scope,
        prompt: 'second',
        continueFrom: 'turn-1',
        appendIfActive: true,
        idempotencyKey: 'next'
      }
    ])
  })

  it('isolates a history-only transfer until removed, without losing either unsent draft', () => {
    const drafts = new Map<string, ChatDraft>()
    const root = () => draftFor(drafts, scope, null, 'pool')
    root().edit('earlier draft')
    const history = [{ role: 'user', text: 'first request' }] as const
    stagePoolEntry(drafts, scope, { history })
    expect(root().snapshot().history).toEqual(history)
    expect(root().snapshot().text).toBe('')
    expect(
      draftFor(drafts, { ...scope, expectedOwner: 'other' }, null, 'pool').snapshot().history
    ).toBeUndefined()
    root().edit('edited draft')
    root().removeHistory()
    expect(root().snapshot().history).toBeUndefined()
    expect(root().snapshot().text).toBe('edited draft')
    root().edit('')
    expect(root().snapshot().text).toBe('earlier draft')
  })

  it('restarts on project chat and discards any previous workspace or unclaimed transfer', () => {
    roanUi.resetAccount(true, 'demo')
    roanUi.closePanel()
    roanUi.openPool({ prompt: 'private draft' })
    roanUi.setTab('workers')
    roanUi.resetAccount(true, 'other')
    // Signing in keeps the workspace the user is in.
    expect(getRoanUiState()).toMatchObject({
      panelOpen: false,
      tab: 'tasks',
      poolEntry: null,
      workspace: null,
      selectedTaskId: null
    })
    roanUi.resetAccount()
  })
})
