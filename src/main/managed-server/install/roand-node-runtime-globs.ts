import {
  ROAND_NODE_RUNTIME_DIR_PREFIX,
  ROAND_NODE_RUNTIME_POSIX_EXECUTABLE,
  ROAND_RUNTIMES_DIRNAME
} from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { ROAND_STANDALONE_POSIX_EXECUTABLE } from '../../../shared/remote-runtime/roand-distribution/roand-standalone-executable'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { RELAY_REMOTE_DIR } from './remote-install-root'
import { ROAND_MACHINE_HOMES_DIRNAME } from '../host-state/roand-machine-home'

/** POSIX shell glob words for roand's pinned Node runtimes; machine homes may hold other architectures, so callers must self-test each match. */
export function roandPosixNodeRuntimeGlobs(): [string, string] {
  const store = `${RELAY_REMOTE_DIR}/${ROAND_RUNTIMES_DIRNAME}/${ROAND_NODE_RUNTIME_DIR_PREFIX}`
  const executable = `/${ROAND_NODE_RUNTIME_POSIX_EXECUTABLE}`
  const machineStores = `${RELAY_REMOTE_DIR}/${ROAND_MACHINE_HOMES_DIRNAME}/`
  return [
    `"$HOME"/${quotePosixShell(store)}*${quotePosixShell(executable)}`,
    `"$HOME"/${quotePosixShell(machineStores)}*/${quotePosixShell(store)}*${quotePosixShell(executable)}`
  ]
}

/** POSIX shell glob words for installed standalone Bun `roand` slots (used by stdio bridge when no Node store is present). */
export function roandPosixStandaloneBinaryGlobs(): [string, string] {
  const base = `${RELAY_REMOTE_DIR}/`
  const executable = `/${ROAND_STANDALONE_POSIX_EXECUTABLE}`
  const machineStores = `${RELAY_REMOTE_DIR}/${ROAND_MACHINE_HOMES_DIRNAME}/`
  return [
    `"$HOME"/${quotePosixShell(base)}*${quotePosixShell(executable)}`,
    `"$HOME"/${quotePosixShell(machineStores)}*/${quotePosixShell(base)}*${quotePosixShell(executable)}`
  ]
}
