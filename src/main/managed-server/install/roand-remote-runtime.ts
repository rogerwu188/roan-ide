import {
  ROAND_BUILD_TARGET_FILENAME,
  ROAND_LAUNCHER_FILENAME,
  ROAND_SERVER_ENTRY_FILENAME,
  ROAND_NODE_RUNTIME_DIR_PREFIX,
  ROAND_NODE_RUNTIME_MARKER_FILENAME,
  ROAND_NODE_RUNTIME_POSIX_EXECUTABLE,
  ROAND_RUNTIMES_DIRNAME,
  roandBunRuntimeFilename
} from '../../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { ROAND_STANDALONE_POSIX_EXECUTABLE } from '../../../shared/remote-runtime/roand-distribution/roand-standalone-executable'
import { assertPosixRoandHost } from './roand-remote-host-support'
import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import { joinRemotePath, type RemoteHostPlatform } from '../../ssh/remote-host/ssh-remote-platform'

// Assign the long slot path once to reduce command size on the wire.
function assignRoandSlot(directory: string): string {
  return `roand_slot=${quotePosixShell(directory.replace(/\/+$/, ''))}; `
}

// Rollback must still accept legacy single-entry slots; standalone binaries need no script entry.
export function selectRoandSlotEntryCommand(host: RemoteHostPlatform, directory: string): string {
  assertPosixRoandHost(host)
  const standalone = `"$roand_slot"/${quotePosixShell(ROAND_STANDALONE_POSIX_EXECUTABLE)}`
  const server = `"$roand_slot"/${quotePosixShell(ROAND_SERVER_ENTRY_FILENAME)}`
  const launcher = `"$roand_slot"/${quotePosixShell(ROAND_LAUNCHER_FILENAME)}`
  return (
    `${assignRoandSlot(directory)}` +
    `if [ -x ${standalone} ]; then roand_entry=; ` +
    `elif [ -f ${server} ]; then roand_entry=${server}; else roand_entry=${launcher}; fi`
  )
}

/** Set $roand_runtime or exit 78; callers decide what an absent marker means. */
export function roandNodeSlotRuntimeCommand(host: RemoteHostPlatform, directory: string): string {
  assertPosixRoandHost(host)
  const nodeMarker = `"$roand_slot"/${quotePosixShell(ROAND_NODE_RUNTIME_MARKER_FILENAME)}`
  const nodeRuntimePrefix = `"\${roand_slot%/*}"/${quotePosixShell(
    `${ROAND_RUNTIMES_DIRNAME}/${ROAND_NODE_RUNTIME_DIR_PREFIX}`
  )}`
  const nodeExecutable = quotePosixShell(`/${ROAND_NODE_RUNTIME_POSIX_EXECUTABLE}`)
  return (
    `${assignRoandSlot(directory)}roand_node_sha=$(cat ${nodeMarker}) || exit 78; ` +
    // The digest becomes a path segment; reject non-SHA256 values.
    // Leading ( keeps the case pattern parseable inside command substitution.
    'case "$roand_node_sha" in ("" | *[!0-9a-f]*) exit 78;; esac; ' +
    '[ "${#roand_node_sha}" -eq 64 ] || exit 78; ' +
    `roand_runtime=${nodeRuntimePrefix}"$roand_node_sha"${nodeExecutable}; ` +
    '[ -x "$roand_runtime" ] || exit 78; '
  )
}

/** Keeps address space small under RLIMIT_AS: undici's WASM memory otherwise reserves 4-9 GiB (#37538).
 * Caps any WASM memory in roand at 64 MiB. Pinned Node only: older host Node rejects the flag. */
const ROAND_PINNED_NODE_FLAGS = '--disable-wasm-trap-handler --wasm-max-mem-pages=1024'

/** Also sets $roand_runtime_flags. Legacy host Node fallback must never hide an incomplete Node or Bun slot. */
export function selectRoandSlotRuntimeCommand(
  host: RemoteHostPlatform,
  directory: string,
  legacyNodePath: string
): string {
  assertPosixRoandHost(host)
  const standalone = quotePosixShell(
    joinRemotePath(host, directory, ROAND_STANDALONE_POSIX_EXECUTABLE)
  )
  const nodeMarker = quotePosixShell(
    joinRemotePath(host, directory, ROAND_NODE_RUNTIME_MARKER_FILENAME)
  )
  const runtime = quotePosixShell(joinRemotePath(host, directory, roandBunRuntimeFilename(host.os)))
  const target = quotePosixShell(joinRemotePath(host, directory, ROAND_BUILD_TARGET_FILENAME))
  return (
    // One compound command: launch chains it with && after cd.
    `if [ -x ${standalone} ]; then roand_runtime=${standalone}; roand_runtime_flags=; ` +
    `elif [ -e ${nodeMarker} ]; then ${roandNodeSlotRuntimeCommand(host, directory)}` +
    `roand_runtime_flags=${quotePosixShell(ROAND_PINNED_NODE_FLAGS)}; ` +
    `elif [ -e ${target} ] || [ -e ${runtime} ]; then ` +
    `[ -x ${runtime} ] || exit 78; roand_runtime=${runtime}; roand_runtime_flags=; ` +
    `else roand_runtime=${quotePosixShell(legacyNodePath)}; roand_runtime_flags=; fi`
  )
}
