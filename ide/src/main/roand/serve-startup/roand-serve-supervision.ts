// `roan serve --supervise` runs roand under a service manager, which restarts it routinely.
import process from 'node:process'
import { ROAN_SERVE_SUPERVISED_ENV } from '../../../shared/remote-runtime/serve-supervisor/serve-supervised-terminal-durability'

/** A supervised service must not hand out terminals that its next restart would kill. */
export class RoandTerminalsNotDurableError extends Error {
  constructor(readonly daemonFailure: string) {
    super(
      `The terminal daemon did not start (${daemonFailure}). This server runs under a service ` +
        'manager, so it will not start with terminals that a restart would lose; the supervisor ' +
        'retries with backoff.'
    )
    this.name = 'RoandTerminalsNotDurableError'
  }
}

/** Read once and drop it, so nothing roand starts inherits it. */
export function takeRoandServeSupervision(env: NodeJS.ProcessEnv = process.env): boolean {
  const supervised = env[ROAN_SERVE_SUPERVISED_ENV] === '1'
  delete env[ROAN_SERVE_SUPERVISED_ENV]
  return supervised
}
