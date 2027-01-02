import { isBuiltin } from 'node:module'
import type { Plugin } from 'vite'

const entry = '/src/main/roan/live/live-channel-entry.ts'
const suffix = '?example-project-channel'

// The desktop also imports the wire codec, worktree helpers and undici. Give their
// child-process copies separate module IDs so Rolldown keeps them in the entry.
export function liveChannelIsolation(): Plugin {
  return {
    name: 'example-project-channel-isolation',
    enforce: 'pre',
    resolveId: {
      filter: { id: /^(?:\.\.?|undici)\// },
      handler(source, importer) {
        if (
          !importer ||
          !(importer.endsWith(suffix) || importer.replaceAll('\\', '/').endsWith(entry))
        ) {
          return null
        }
        return this.resolve(`${source}${suffix}`, importer, { skipSelf: true })
      }
    },
    generateBundle(_options, bundle) {
      const channel = bundle['example-project-channel.js']
      if (channel?.type !== 'chunk') {
        return
      }
      // The shared Rolldown bootstrap is always covered by the node-*.js unpack rule.
      for (const id of [...channel.imports, ...channel.dynamicImports]) {
        if (!isBuiltin(id) && !/^chunks\/node-rolldown-runtime-[\w-]+\.js$/.test(id)) {
          this.error(`example-project-channel.js cannot depend on ${id} in a plain Node installation`)
        }
      }
    }
  }
}
