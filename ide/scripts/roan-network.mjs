// From ide/: ROAN_BACKGROUND_LAUNCH=1 node scripts/roan-network.mjs [250|300|cut]
import { build } from 'esbuild'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { createHash } from 'node:crypto'
import { mkdtemp, rm, readdir, readFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as sleep } from 'node:timers/promises'

const root = await mkdtemp(join(tmpdir(), 'roan-network-'))
const MiB = 1024 * 1024
const block = MiB / 4
const data = Buffer.alloc(50 * MiB)
for (let i = 0; i < data.length; i++) {
  data[i] = i % 251
}
const hash = (bytes) => createHash('sha256').update(bytes).digest('hex')
const taskId = 'sample_task'
const project = 'sample'
let records = []
let rtt, loss, cut, start, sent, calls, lost
// Seeded loss per 1460-byte simulated packet. A lossy window costs one extra RTT.
function delay(bytes, seed) {
  let retry = false
  for (let i = 0; i < bytes; i += 1460) {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0
    if (seed / 2 ** 32 < loss) {
      retry = true
      lost++
    }
  }
  return (retry ? rtt : 0) + (bytes / MiB) * 500
}
const offline = () => performance.now() - start >= cut && performance.now() - start < cut + 20000
const site = createServer(async (req, res) => {
  const path = req.url.split('?')[0]
  const call = { path, at: Math.round(performance.now() - start), range: req.headers.range }
  calls.push(call)
  res.on('close', () => {
    call.ms = Math.round(performance.now() - start) - call.at
  })
  req.resume()
  if (offline()) {
    return res.destroy()
  }
  await sleep(rtt + delay(1, calls.length * 7919))
  if (offline()) {
    return res.destroy()
  }
  if (path.startsWith('/storage/')) {
    if (req.headers.authorization) {
      throw new Error('unexpected storage credential')
    }
    const index = Number(path.split('/').pop())
    const { size } = records[index]
    const range = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range || '')
    const first = range ? Number(range[1]) : 0
    const end = range?.[2] ? Number(range[2]) + 1 : size
    if (range) {
      res.setHeader('Content-Range', `bytes ${first}-${end - 1}/${size}`)
    }
    res.writeHead(range ? 206 : 200, {
      'Accept-Ranges': 'bytes',
      'Content-Length': end - first,
      ETag: '"fixed"'
    })
    res.flushHeaders()
    for (let pos = first; pos < end; pos += block) {
      const n = Math.min(block, end - pos)
      await sleep(delay(n, 42 + pos + index * 1237))
      if (res.destroyed || offline()) {
        return res.destroy()
      }
      sent += n
      res.write(data.subarray(pos, pos + n))
    }
    return res.end()
  }
  res.setHeader('Content-Type', 'application/json')
  res.end(
    JSON.stringify(
      {
        '/v1/projects': { projects: [{ name: project }] },
        '/v1/version': { version: '0.6.0' },
        '/v1/events': { events: [] },
        '/v1/tasks':
          req.method === 'POST' ? { id: taskId, project } : { tasks: [{ id: taskId, project }] },
        [`/v1/tasks/${taskId}`]: { id: taskId, project, attachments: records },
        [`/v1/tasks/${taskId}/events/recent`]: { events: [] }
      }[path]
    )
  )
})
site.listen(0, '127.0.0.1')
await once(site, 'listening')
const base = `http://127.0.0.1:${site.address().port}`
try {
  const outfile = join(root, 'client.cjs')
  const source = await readFile('src/renderer/src/components/roan/use-roan-task-feed.ts', 'utf8')
  await build({
    stdin: {
      contents: `
      export * from './src/main/roan/roan-chat-attachments'
      export * from './src/main/roan/roan-client'
      export {reviewOwner} from './src/main/roan/roan-review-comments'
    `,
      resolveDir: process.cwd()
    },
    platform: 'node',
    bundle: true,
    outfile,
    plugins: [
      {
        name: 'synthetic-account',
        setup(b) {
          b.onResolve(
            { filter: /\/(roan-settings|roan-keychain|roan-service-site|main-translate)$/ },
            (args) => ({ path: args.path, namespace: 'stub' })
          )
          b.onLoad({ filter: /.*/, namespace: 'stub' }, () => ({
            contents: `
        export const loadRoanKey=async()=>({key:'synthetic',email:'local@example.invalid'})
        export const redactKey=x=>x,readRoanSettings=()=>({}),resolveRoanBaseUrl=()=>'${base}',readRoanBaseUrl=resolveRoanBaseUrl
        export const mainI18n={language:'en'},translateMain=(_,s)=>s,serviceSite=()=>{},siteCredential=()=>{}
      `
          }))
        }
      }
    ]
  })
  const { pathToFileURL } = await import('node:url')
  const api = (await import(pathToFileURL(outfile))).default
  const scope = { expectedOwner: api.reviewOwner(base, 'local@example.invalid'), project, taskId }
  for (const mode of process.argv.length > 2 ? process.argv.slice(2) : ['250', '300', 'cut']) {
    rtt = mode === '300' ? 300 : 250
    loss = mode === '300' ? 0.03 : mode === '250' ? 0.01 : 0
    async function measure(name, run, interrupt = 100) {
      calls = []
      sent = lost = 0
      cut = mode === 'cut' ? interrupt : Infinity
      start = performance.now()
      const ok = await run()
      const ms = Math.round(performance.now() - start)
      console.log(JSON.stringify({ mode, name, ok, ms, requests: calls.length, sent, lost, calls }))
    }
    records = []
    await measure(
      'submit',
      async () =>
        (await api.submitTask({ ...scope, prompt: 'test', idempotencyKey: `test-${mode}` })).ok
    )
    await measure('project', async () => {
      const [projects, version] = await Promise.all([
        api.listProjects(),
        api.supportsDispatchTools()
      ])
      return projects.ok && version
    })
    // Mirror the feed's ordering. Time until both JSON responses are available, excluding painting.
    async function pair(a, b, parallel) {
      const [first, second] = parallel ? await Promise.all([a(), b()]) : [await a(), await b()]
      return first.ok && second.ok
    }
    await measure('conversation', () =>
      pair(
        () => api.getTask(taskId),
        () => api.getTaskEvents(taskId),
        source.includes('useTaskEvents(selectedId')
      )
    )
    await measure('list', () =>
      pair(
        () => api.listTasks({ project }),
        () => api.listEvents({ limit: 30 }),
        !source.includes('const ev = await window.api.roan.listEvents')
      )
    )
    for (const [count, size] of [
      [1, MiB],
      [200, 4096],
      [1, 50 * MiB]
    ]) {
      const sha256 = hash(data.subarray(0, size))
      records = Array.from({ length: count }, (_, i) => ({
        name: `${i}.dat`,
        role: 'output',
        status: 'ready',
        size,
        sha256,
        id: `a_${i.toString(16).padStart(16, '0')}`,
        download_url: `${base}/storage/${i}`
      }))
      const directory = await mkdtemp(join(root, 'files-'))
      await measure(
        `${count}x${size}`,
        async () => {
          let saved = 0
          const target = { directory, saved: () => saved++ }
          for (let i = 0; i < count; i += 8) {
            const results = await Promise.all(
              records.slice(i, i + 8).map(({ id }) => api.saveChatOutput({ ...scope, id }, target))
            )
            if (results.some((out) => !out.ok)) {
              return false
            }
          }
          return saved === count
        },
        size === MiB ? 700 : 2000
      )
      for (const file of await readdir(directory)) {
        if (file.endsWith('.part') || hash(await readFile(join(directory, file))) !== sha256) {
          throw new Error('invalid file')
        }
      }
    }
  }
} finally {
  site.close()
  await rm(root, { recursive: true, force: true })
}
