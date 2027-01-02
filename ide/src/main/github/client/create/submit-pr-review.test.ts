import { expect, it, vi } from 'vitest'
import { submitPRReview } from './submit-pr-review'
const { requests } = vi.hoisted(() => ({ requests: [] as string[] }))
vi.mock('../../repositories/github-api-repository', () => ({
  resolveGitHubRepoExecution: async () => ({
    ownerRepo: { owner: 'example', repo: 'harbor' },
    ghOptions: {}
  })
}))
vi.mock('../../../git/command-runner/hosted-cli/gh-exec-file', () => ({
  ghExecFileAsync: async (args: string[], opts: { stdin?: string }) => {
    if (args.includes('POST') && opts.stdin) {
      requests.push(opts.stdin)
    }
    return { stdout: 'a'.repeat(40) }
  }
}))
it('pins approvals to the reviewed commit and preserves indentation on submission', async () => {
  const input = {
    prNumber: 42,
    event: 'APPROVE' as const,
    body: '  indented',
    commitId: 'b'.repeat(40)
  }
  expect(await submitPRReview('harbor', input)).toMatchObject({
    ok: false,
    errorCode: 'github.reviewHeadChanged'
  })
  expect(
    await submitPRReview('harbor', { ...input, event: 'REQUEST_CHANGES', body: '  ' })
  ).toMatchObject({ ok: false, errorCode: 'github.reviewBodyRequired' })
  expect(requests).toHaveLength(0)
  expect(await submitPRReview('harbor', { ...input, commitId: 'a'.repeat(40) })).toEqual({
    ok: true
  })
  expect(requests.map((x) => JSON.parse(x))).toEqual([
    { event: 'APPROVE', body: '  indented', commit_id: 'a'.repeat(40) }
  ])
})
