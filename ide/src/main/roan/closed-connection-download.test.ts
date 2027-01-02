import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer, type Server } from 'node:https'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { promisify } from 'node:util'
import electron from 'electron'
import { build } from 'esbuild'
import { afterAll, beforeAll, expect, it } from 'vitest'
import { createSelfSignedCertForHost } from '../network/node-env-proxy-fetch.test-fixture'

const run = promisify(execFile)
// 31 parts of 256 KiB, so some response always ends while its reader is paused.
const data = Buffer.alloc(31 * 256 * 1024, 'closed connection ')
const sha256 = createHash('sha256').update(data).digest('hex')
const directory = mkdtempSync(join(tmpdir(), 'roan-closed-connection-'))
const script = join(directory, 'download.mjs')
const ca = join(directory, 'ca.pem')
let server: Server
let closed = 0

beforeAll(async () => {
  const { key, cert } = createSelfSignedCertForHost('localhost')
  writeFileSync(ca, cert)
  await build({
    entryPoints: [join(import.meta.dirname, 'closed-connection-download.test-fixture.ts')],
    outfile: script,
    bundle: true,
    platform: 'node',
    format: 'esm',
    external: ['electron'],
    banner: {
      js: "import { createRequire } from 'node:module'; const require = createRequire(import.meta.url);"
    }
  })
  server = createServer({ key, cert }, (request, response) => {
    const [, from, to] = /^bytes=(\d+)-(\d+)$/.exec(request.headers.range!)!.map(Number)
    closed++
    response.writeHead(206, {
      Connection: 'close',
      'Content-Length': to! - from! + 1,
      'Content-Range': `bytes ${from}-${to}/${data.length}`
    })
    response.end(data.subarray(from, to! + 1))
  })
  await new Promise<void>((resolve) => server.listen(0, resolve))
})

afterAll(() => {
  server.close()
  rmSync(directory, { recursive: true })
})

it.each([
  ['a slow reader', 'reader', sha256],
  ['a slow disk', 'disk', sha256],
  ['a download cancelled halfway', 'cancel', 'cancelled']
])(
  'survives %s when the server closes every connection',
  async (_name, mode, expected) => {
    const before = closed
    const url = `https://localhost:${(server.address() as AddressInfo).port}/`
    const { stdout } = await run(
      electron as unknown as string,
      [script, url, String(data.length), sha256, mode],
      {
        env: { ...process.env, ELECTRON_RUN_AS_NODE: '1', NODE_EXTRA_CA_CERTS: ca },
        timeout: 60_000
      }
    )
    expect(stdout).toBe(expected)
    expect(closed - before).toBeGreaterThan(2)
  },
  70_000
)
