// Plain-Node runtime entrypoint loaded by `roan serve --supervise` update helpers after electron-vite replaces out/main.
export { evaluateRoandActivation } from './activation/roand-activation-gate'
export {
  resolveRoandActivationReadinessTimeout,
  withRoandActivationLock
} from './activation/roand-activation-lock'
export { withActivatedVersion } from './activation/roand-activation-record'
export { captureRoandActivationSnapshot } from './activation/roand-activation-snapshot-capture'
export {
  readRoandCandidateProcess,
  roandCandidateWasLastOwner,
  stopRecordedRoandCandidate
} from './activation/roand-foreground-candidate-process'
export { putTransactionIncumbentBack } from './activation/roand-transaction-incumbent'
export {
  readRoandActivationRecord,
  readRoandActivationRecordStrict,
  writeRoandActivationRecord
} from './activation/roand-activation-record-store'
export { recoverInterruptedRoandActivation } from './activation/roand-activation-recovery'
export { writeRoandActivationTransaction } from './activation/roand-activation-transaction-store'
export {
  createRoandActivationTransaction,
  withRoandActivationCandidateProcess,
  withRoandActivationCandidateReady,
  withRoandActivationIncumbentStopped,
  withRoandActivationSnapshot
} from './activation/roand-activation-transaction-transitions'
export {
  initRoandHeldFenceTokenFile,
  ROAND_HELD_FENCE_TOKENS_FILE_NAME
} from './activation/roand-held-fence-tokens'
export { roandSnapshotPath, recoverRoandIncumbent } from './activation/roand-incumbent-recovery'
export { ROAND_SHUTDOWN_DEADLINE_MS } from '../roand/host-lifecycle/managed-stop/roand-stop-deadlines'
export { resolveRoandSlotIdentity } from './activation/roand-recovery-slot'
export { rollBackUnchangedRoandActivation } from './activation/roand-unchanged-state-rollback'
export { roandSnapshotsRoot } from './host-state/roand-snapshot-room'
export { execRoandStateMutationOr } from './host-state/roand-state-mutation-exec'
export {
  captureRoandStateSnapshotCommand,
  roandSnapshotDirName,
  parseRoandSnapshotCapture
} from './host-state/roand-state-snapshot'
export { roandSnapshotFailureReason } from './host-state/roand-state-snapshot-space'
export { createLocalRoandHostTransport } from './install/roand-local-host-transport'
export { readRemoteRoandBuildHash } from './install/roand-remote-build-hash'
export { gcOldRoandVersions } from './install/roand-remote-gc'
export { roandRemoteBaseDir } from './install/roand-remote-windows-node'
export { acquireProfileStateMaintenance } from '../persistence/profile-state/access/profile-state-access'
export { ROAND_INSTALL_MODEL, remoteInstallVersionDirRegex } from './install/remote-install-model'
export { gcRemoteNodeRuntimeStore } from './install/remote-node-runtime-store-gc'
export {
  computeRemoteInstallDir,
  isRemoteInstallComplete
} from './install/remote-versioned-install'
export { getRemoteHostPlatform } from '../ssh/remote-host/ssh-remote-platform'
