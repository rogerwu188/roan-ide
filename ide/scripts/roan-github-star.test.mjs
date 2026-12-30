// Run offline with node --test ide/scripts/roan-github-star.test.mjs.
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import test from 'node:test'

const fixtures = new Map([
  ['../../../git/command-runner/hosted-cli/gh-exec-file',
    'export const ghExecFileAsync = (...args) => globalThis.fakeGh(...args)'],
  ['../../../git/command-runner/hosted-cli/default-wsl-cli-fallback',
    'export const runAsDefaultWslCliUserAct = act => act()'],
  ['../../api/rate-limit',
    'export const rateLimitGuard = () => ({ blocked: false }), noteRateLimitSpend = () => {}']
])
registerHooks({
  resolve(id, context, next) {
    if (fixtures.has(id)) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(fixtures.get(id)) }
    }
    if (id.startsWith('.') && !id.endsWith('.ts')) return next(id + '.ts', context)
    return next(id, context)
  }
})

const { checkRoanStarred, starRoan } = await import('../src/main/github/client/fetch/roan-star.ts')
const { handleRoanStarClick, openRoanGitHub } = await import(
  '../src/renderer/src/components/star-nag/roan-star-actions.ts'
)

test('Open GitHub and both browser fallbacks only open the public project root', async () => {
  const opened = []
  globalThis.window = { api: { shell: { openUrl: async url => opened.push(url) } } }
  await openRoanGitHub()
  for (const source of ['landing', 'settings']) {
    await handleRoanStarClick(source, 'web-fallback', assert.fail)
    await handleRoanStarClick(source, 'starring', assert.fail)
  }
  assert.deepEqual(opened, Array(3).fill('https://github.com/rogerwu188/roan-ide'))
})

test('a rejected Star IPC goes to browser mode without claiming success or opening a page', async () => {
  globalThis.window = { api: { gh: { starRoan: async () => { throw Error('offline') } } } }
  const states = []
  await handleRoanStarClick('landing', 'not-starred', state => states.push(state))
  assert.deepEqual(states, ['starring', 'web-fallback'])
})

test('probe is GET only, failed PUT preserves the negative result, only success completes', async () => {
  const calls = []
  const completed = []
  const states = []
  const endpoint = 'user/starred' + new URL('https://github.com/rogerwu188/roan-ide').pathname
  globalThis.fakeGh = async (args, { host }) => {
    calls.push([host, ...args])
    if (calls.length === 1) throw Error('HTTP 404')
    if (calls.length === 2) throw Error('HTTP 403')
    return { stdout: '', stderr: '' }
  }
  globalThis.window = {
    api: { gh: { starRoan }, starNag: { complete: async () => completed.push(states.at(-1)) } }
  }
  assert.equal(await checkRoanStarred(), false)
  assert.deepEqual(calls, [['github.com', 'api', '--include', endpoint]])
  const put = ['github.com', 'api', '-X', 'PUT', endpoint]
  await handleRoanStarClick('landing', 'not-starred', state => states.push(state))
  assert.deepEqual(states, ['starring', 'web-fallback'])
  assert.deepEqual(completed, [])
  assert.equal(await checkRoanStarred(), false)
  assert.deepEqual(calls.slice(1), [put])

  states.length = 0
  await handleRoanStarClick('settings', 'not-starred', state => states.push(state))
  assert.deepEqual(states, ['starring', 'starred'])
  assert.deepEqual(completed, ['starred'])
  assert.equal(await checkRoanStarred(), true)
  assert.deepEqual(calls.slice(1), [put, put])
})
