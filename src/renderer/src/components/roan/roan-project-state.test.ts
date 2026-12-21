import { afterEach, expect, it, vi } from 'vitest'
import {
  applyRoanProjectOptions,
  createRoanProject,
  getRoanProjectState,
  refreshRoanProjects,
  resetRoanProjects
} from './roan-project-state'

afterEach(() => {
  resetRoanProjects()
  vi.unstubAllGlobals()
})

it('keeps the newly selected project when an older list request finishes late', async () => {
  const oldProject = { name: 'alpha' }
  const newProject = { name: 'p-12345678', display_name: '新项目' }
  const refresh = Promise.withResolvers<{ ok: true; projects: { name: string }[] }>()
  vi.stubGlobal('window', {
    api: {
      roan: {
        getSettings: async () => ({ lastProject: 'alpha' }),
        listProjects: () => refresh.promise,
        createProject: async () => ({ ok: true, project: newProject }),
        updateSettings: async () => ({})
      }
    }
  })
  applyRoanProjectOptions([oldProject])
  const pending = refreshRoanProjects()
  await createRoanProject('新项目')
  refresh.resolve({ ok: true, projects: [oldProject] })
  await pending
  expect(getRoanProjectState()).toMatchObject({
    current: 'p-12345678',
    projects: [oldProject, newProject],
    loading: false
  })
})

function stubRoan(overrides: Record<string, unknown>, listed: { name: string }[] = []) {
  const roan = {
    getSettings: async () => ({}),
    listProjects: vi.fn(async () => ({ ok: true, projects: listed })),
    createProject: vi.fn(async () => ({ ok: false })),
    addProjectRepo: vi.fn(async () => ({ ok: true })),
    updateSettings: vi.fn(async () => ({})),
    ...overrides
  }
  vi.stubGlobal('window', { api: { roan } })
  return roan
}

it('creates a project with the web onboarding fields, refreshes and selects it', async () => {
  const created = { name: 'p-abcd1234', display_name: '新项目' }
  const roan = stubRoan(
    { createProject: vi.fn(async () => ({ ok: true, project: created })) },
    [{ name: 'alpha' }, created]
  )
  applyRoanProjectOptions([{ name: 'alpha' }])
  const res = await createRoanProject(' 新项目 ', { defaultAdapter: 'codex' })
  expect(res).toEqual({ ok: true, project: created })
  expect(roan.createProject).toHaveBeenCalledWith('新项目', { defaultAdapter: 'codex' })
  expect(roan.addProjectRepo).not.toHaveBeenCalled()
  expect(roan.listProjects).toHaveBeenCalledTimes(1)
  expect(roan.updateSettings).toHaveBeenCalledWith({ lastProject: 'p-abcd1234' })
  expect(getRoanProjectState()).toMatchObject({
    current: 'p-abcd1234',
    projects: [{ name: 'alpha' }, created],
    error: null
  })
})

it('returns the server error_msg verbatim when creation fails', async () => {
  const roan = stubRoan({
    createProject: vi.fn(async () => ({
      ok: false,
      errorCode: 'BAD_PROJECT',
      errorMsg: '已有同名项目「新项目」'
    }))
  })
  applyRoanProjectOptions([{ name: 'alpha' }])
  const res = await createRoanProject('新项目', { defaultAdapter: '' })
  expect(res).toEqual({ ok: false, errorMsg: '已有同名项目「新项目」' })
  expect(roan.addProjectRepo).not.toHaveBeenCalled()
  expect(getRoanProjectState()).toMatchObject({ current: '', projects: [{ name: 'alpha' }] })
})

it('rejects names over 32 characters before calling the server', async () => {
  const roan = stubRoan({})
  const res = await createRoanProject('项'.repeat(33), { defaultAdapter: '' })
  expect(res).toEqual({ ok: false, errorMsg: '项目名最多 32 个字' })
  expect(roan.createProject).not.toHaveBeenCalled()
})

it('reports a failed repository link without blocking the new project', async () => {
  const created = { name: 'demo', display_name: 'demo' }
  const roan = stubRoan(
    {
      createProject: vi.fn(async () => ({ ok: true, project: created })),
      addProjectRepo: vi.fn(async () => ({
        ok: false,
        errorCode: 'BAD_REPO',
        errorMsg: '仓库格式不对'
      }))
    },
    [created]
  )
  const res = await createRoanProject('demo', {
    defaultAdapter: 'claude_code',
    repo: ' acme/web '
  })
  expect(roan.addProjectRepo).toHaveBeenCalledWith('demo', 'acme/web')
  expect(res).toEqual({
    ok: true,
    project: created,
    repoError: '项目已创建，但关联仓库 acme/web 失败：仓库格式不对'
  })
  expect(getRoanProjectState().current).toBe('demo')
})

it('links the repository silently when the server accepts it', async () => {
  const created = { name: 'demo' }
  const roan = stubRoan(
    { createProject: vi.fn(async () => ({ ok: true, project: created })) },
    [created]
  )
  const res = await createRoanProject('demo', { repo: 'acme/web' })
  expect(roan.createProject).toHaveBeenCalledWith('demo', { defaultAdapter: '' })
  expect(roan.addProjectRepo).toHaveBeenCalledWith('demo', 'acme/web')
  expect(res).toEqual({ ok: true, project: created })
  expect(getRoanProjectState().current).toBe('demo')
})
