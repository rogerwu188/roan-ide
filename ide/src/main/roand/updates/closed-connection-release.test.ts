import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:https'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { promisify } from 'node:util'
import { build } from 'esbuild'
import { expect, it } from 'vitest'
import { createSelfSignedCertForHost } from '../../network/node-env-proxy-fetch.test-fixture'

it('finishes a release download when the server closes during a slow write', async () => {
  const directory = mkdtempSync(join(tmpdir(), 'roand-release-'))
  const script = join(directory, 'download.cjs')
  const ca = join(directory, 'ca.pem')
  const { key, cert } = createSelfSignedCertForHost('127.0.0.1')
  const data = Buffer.alloc(256 * 1024, 'closed connection ')
  const server = createServer({ key, cert }, (_request, response) => {
    response.writeHead(200, { Connection: 'close', 'Content-Length': data.length })
    response.end(data)
  })
  try {
    writeFileSync(ca, cert)
    await build({
      entryPoints: [join(import.meta.dirname, 'closed-connection-release.test-fixture.ts')],
      outfile: script,
      bundle: true,
      platform: 'node'
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    const origin = `https://127.0.0.1:${(server.address() as AddressInfo).port}`
    const { stdout } = await promisify(execFile)(
      process.env.ROAN_TEST_NODE_EXECUTABLE ?? process.execPath,
      [script, origin],
      {
        env: { ...process.env, ROAN_E2E_USER_DATA_DIR: directory, NODE_EXTRA_CA_CERTS: ca },
        timeout: 15_000
      }
    )
    expect(stdout).toBe(createHash('sha256').update(data).digest('hex').repeat(32))
  } finally {
    server.close()
    rmSync(directory, { recursive: true, force: true })
  }
}, 20_000)
