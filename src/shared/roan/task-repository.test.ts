import { describe, expect, it } from 'vitest'
import { taskRepositoryFields, taskResultBranch } from './task-repository'

const task = { id: 't_42', status: 'succeeded', repo: 'team/site' }
const receipt = { seq: 1, ts: '', task_id: 't_42', type: 'finished', branch: 'ar/t_42' }

describe('ROAN task repository', () => {
  it('only sends repository fields when a repo is explicitly chosen', () => {
    expect(
      taskRepositoryFields({ prompt: 'test', cwd: '/work', repo: ' ', baseRef: 'main', push: true })
    ).toEqual({})
    expect(taskRepositoryFields({ prompt: 'test', repo: ' team/site ' })).toEqual({
      repo: 'team/site',
      push: true
    })
    expect(
      taskRepositoryFields({
        prompt: 'test',
        repo: 'git@github.com:team/site.git',
        baseRef: ' release ',
        push: false
      })
    ).toEqual({
      repo: 'git@github.com:team/site.git',
      base_ref: 'release',
      push: false
    })
  })

  it('rejects embedded login info and URL queries before a task can be persisted', () => {
    for (const repo of [
      'https://user@github.com/team/site.git',
      'https://github.com/team/site?x=1'
    ]) {
      expect(taskRepositoryFields({ prompt: 'test', repo })).toBeNull()
      expect(taskResultBranch({ ...task, repo, receipts: [receipt] })?.url).toBeNull()
    }
  })

  it('uses the actual receipt or push target instead of the local working branch', () => {
    const result = { branch: 'ar/local', push: { pushed: true, branch: 'ar/published' } }
    for (const repo of [
      'team/site',
      'https://github.com/team/site.git',
      'git@github.com:team/site.git',
      'ssh://git@github.com/team/site.git'
    ]) {
      expect(taskResultBranch({ ...task, repo, result, receipts: [receipt] })?.url).toBe(
        'https://github.com/team/site/tree/ar/t_42'
      )
    }
    expect(taskResultBranch({ ...task, result })?.url).toBe(
      'https://github.com/team/site/tree/ar/published'
    )
  })

  it('never opens a local-only branch or an invalid ref as a remote result', () => {
    const result = { branch: 'ar/t_42' }
    expect(taskResultBranch({ ...task, result, push: null })).toEqual({
      name: 'ar/t_42',
      unpublished: true,
      url: null
    })
    expect(
      taskResultBranch({ ...task, result: { ...result, push: { pushed: false } } })?.url
    ).toBeNull()
    expect(taskResultBranch({ ...task, branch: 'ar/../../settings' })?.url).toBeNull()
  })
})
