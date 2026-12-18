import { createHash } from 'node:crypto'
import { readFileSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'
import { ROAND_SERVER_ENTRY_FILENAME } from '../../shared/remote-runtime/roand-distribution/roand-artifacts'
import {
  assertRoandServerRuntime,
  handoffToBundledRoand
} from './runtime-launch/roand-bundled-runtime'
import { ROAND_EXIT_CONFIGURATION } from './serve-startup/roand-configuration-exit'
import { enableManagedRoandCompileCache } from './runtime-launch/roand-compile-cache'

declare const ROAND_SERVER_SHA256: string

let loadServer: (() => void) | undefined

try {
  if (!handoffToBundledRoand()) {
    assertRoandServerRuntime()
    const entry = realpathSync(process.argv[1] ?? __filename)
    const server = join(dirname(entry), ROAND_SERVER_ENTRY_FILENAME)
    if (createHash('sha256').update(readFileSync(server)).digest('hex') !== ROAND_SERVER_SHA256) {
      throw new Error('The ROAN IDE server does not match its launcher')
    }
    loadServer = () => {
      enableManagedRoandCompileCache(dirname(entry))
      createRequire(entry)(server)
    }
  }
} catch (error) {
  console.error('roand: failed to launch:', error)
  process.exit(ROAND_EXIT_CONFIGURATION)
}

loadServer?.()
