import { NODE_RUNTIME_PIN } from '../../node-runtime/node-runtime-pin'
import type { RoandPreflightRuntimeIdentity } from './roand-profile-preflight'

/** What a Node slot's candidate must report: the pinned runtime, never a host Node. */
export const ROAND_NODE_RUNTIME_IDENTITY: RoandPreflightRuntimeIdentity = {
  runtime: 'node',
  runtimeVersion: NODE_RUNTIME_PIN.version
}
