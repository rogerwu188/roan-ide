import { Writable } from 'node:stream'
import { enableOsTrustForRoanRequests } from '../../network/node-system-ca'
import { fetchWithVerifiedRedirects } from './roand-release-source'
import { streamAndHashDownload } from './roand-release-stream'

async function download(origin: string) {
  const { response } = await fetchWithVerifiedRedirects(origin, {
    fixtureOrigin: origin,
    headersTimeoutOnly: true
  })
  // Force the real updater to wait for drain while the peer sends its final TLS records.
  const fileStream = new Writable({
    highWaterMark: 1,
    write(_chunk, _encoding, done) {
      setTimeout(done, 5)
    }
  })
  return streamAndHashDownload(response, '', { fileStream })
}

async function run() {
  await enableOsTrustForRoanRequests()
  // Several connections finish at different points in the read/drain cycle.
  for (let batch = 0; batch < 4; batch++) {
    const digests = await Promise.all(Array.from({ length: 8 }, () => download(process.argv[2]!)))
    for (const digest of digests) {
      process.stdout.write(digest)
    }
  }
}

void run()
