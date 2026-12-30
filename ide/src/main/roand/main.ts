import '../memory/host-malloc-tunables-claim'
import '../ipc/pty/host-env/inherited-roan-identity-claim'
import { readFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import process from 'node:process'
import {
  ROAND_VERSION,
  ROAND_VERSION_FILENAME
} from '../../shared/remote-runtime/roand-distribution/roand-artifacts'
import { installSiblingDir } from '../../shared/runtime/install-sibling-require'
import { main } from './serve-startup/roand-command-startup'
import { resolveRoandExitCode } from './serve-startup/roand-exit-code'
import { reserveServeStdoutForReadiness } from '../server/serve-stdout-boundary'
import {
  evaluateRoandNativePreflightReport,
  runRoandNativePreflightVerdict
} from './native-runtime/roand-native-preflight'
import {
  ROAND_PROFILE_PREFLIGHT_FLAG,
  ROAND_STARTUP_PREFLIGHT_FLAG
} from '../../shared/remote-runtime/roand-distribution/roand-profile-preflight'
import { onNodePtyLoadFailure } from '../providers/pty/node-pty-load-failure'
import {
  confirmBundledRoandStartupQualified,
  discardBundledRoandStartupQualification,
  forgetBundledRoandStartupQualification,
  preflightBundledRoandStartup,
  runRoandProfilePreflight
} from './runtime-launch/roand-profile-preflight'
import { assertRoandServerRuntime } from './runtime-launch/roand-bundled-runtime'
import {
  formatRoandNativePreflightReport,
  ROAND_NATIVE_PREFLIGHT_FLAG
} from '../../shared/remote-runtime/roand-distribution/roand-native-preflight-report'
import {
  ROAND_CANCEL_MANAGED_STOP_FLAG,
  ROAND_COMPLETE_MANAGED_STOP_FLAG
} from '../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import {
  ROAND_WINDOWS_BREAKAWAY_CONTRACT,
  WINDOWS_BREAKAWAY_LAUNCH_FLAG
} from '../../shared/remote-runtime/roand-lifecycle/windows-breakaway-launch'
import { runWindowsBreakawayLaunchIfRequested } from './runtime-launch/windows-breakaway-launcher'
import { parseArgs } from './serve-startup/roand-command-arguments'
import { ROAND_RECLAIM_STALE_LOCK_FLAG } from '../../shared/remote-runtime/roand-lifecycle/roand-stale-lock-reclaim'
import { installFatalSignalListenerGuard } from '../crash-reporting/fatal-signal-listener-guard'
import { probeRustPtyHostReadiness } from '../pty/rust-pty-host/rust-pty-binary-path'
import { ROAND_STARTUP_FAILURE_PREFIX } from '../../shared/remote-runtime/roand-lifecycle/roand-startup-failure'

// A fatal V8 trap must crash, never spin on a JS fault-signal listener.
installFatalSignalListenerGuard()

function failStartup(error: unknown): void {
  console.error(ROAND_STARTUP_FAILURE_PREFIX, error)
  // Distinguish configuration refusals so supervisors cannot restart-spin on them.
  process.exit(resolveRoandExitCode(error))
}

// A resolved plain-Node module graph proves the build guard; skip probes, ports and data-root locks.
if (process.argv.includes('--roand-smoke-load-check')) {
  // Activation loads lazily at startup; load it here so the guard still covers its graph.
  void import('../backend/core-runtime-activation').then(() => process.exit(0), failStartup)
} else if (process.argv[2] === '--roand-structured-provider-load-check') {
  // One-shot launch and stop commands must skip server startup and preflights.
  void import('./native-runtime/roand-structured-provider-smoke')
    .then(({ smokeLoadRoandStructuredProviders }) => smokeLoadRoandStructuredProviders())
    .then(() => process.exit(0))
    .catch(failStartup)
} else if (process.argv[2] === WINDOWS_BREAKAWAY_LAUNCH_FLAG) {
  runWindowsBreakawayLaunchIfRequested(ROAND_WINDOWS_BREAKAWAY_CONTRACT, process.argv)
} else if (
  process.argv[2] === ROAND_COMPLETE_MANAGED_STOP_FLAG ||
  process.argv[2] === ROAND_CANCEL_MANAGED_STOP_FLAG
) {
  void import('./host-lifecycle/managed-stop/roand-managed-stop-command').then(
    ({ runRoandManagedStopCommandAndExit }) =>
      runRoandManagedStopCommandAndExit(process.argv.slice(2))
  )
} else if (process.argv[2] === ROAND_RECLAIM_STALE_LOCK_FLAG) {
  void import('./instance-lock/roand-stale-lock-reclaim').then(
    ({ runRoandStaleLockReclaimCommandAndExit }) =>
      runRoandStaleLockReclaimCommandAndExit(process.argv.slice(2))
  )
} else {
  startRoandProcess()
}

async function readRoandCliVersion(): Promise<string> {
  try {
    const raw = (
      await readFile(join(installSiblingDir(dirname(__filename)), ROAND_VERSION_FILENAME), 'utf8')
    ).trim()
    if (raw) {
      return raw
    }
  } catch {
    // Fall back to the compiled version constant when `.version` is absent (dev runs).
  }
  return ROAND_VERSION
}

function startRoandProcess(): void {
  try {
    const argv = process.argv.slice(2)
    if ((argv.includes('--version') || argv.includes('-v')) && parseArgs(argv).version) {
      void readRoandCliVersion().then((version) => {
        process.stdout.write(`${version}\n`)
        process.exit(0)
      }, failStartup)
      return
    }
    if ((argv.includes('--help') || argv.includes('-h')) && parseArgs(argv).help) {
      void main(argv).catch(failStartup)
      return
    }
    assertRoandServerRuntime()
    const flag = process.argv[2]
    if (flag === ROAND_NATIVE_PREFLIGHT_FLAG && process.argv.length === 3) {
      void evaluateRoandNativePreflightReport()
        .then(({ status, reason }) => {
          const report = formatRoandNativePreflightReport(status, reason)
          process.stdout.write(`${report}\n`, () => process.exit(0))
        })
        .catch(failStartup)
    } else if (
      (flag === ROAND_STARTUP_PREFLIGHT_FLAG && process.argv.length === 4) ||
      (flag === ROAND_PROFILE_PREFLIGHT_FLAG &&
        (process.argv.length === 4 || process.argv.length === 5))
    ) {
      void runRoandProfilePreflight(process.argv[3], {
        nativeFeatures: flag === ROAND_PROFILE_PREFLIGHT_FLAG,
        servedUserDataPath: process.argv[4]
      })
        // The owner reads EOF; lingering native handles must not keep this probe alive.
        .then(() => process.stdout.write('', () => process.exit(0)))
        .catch(failStartup)
    } else {
      // Stdout is the readiness API; send incidental diagnostics to stderr.
      reserveServeStdoutForReadiness()
      void preflightBundledRoandStartup()
        .then(async (qualified) => {
          onNodePtyLoadFailure(() => void discardBundledRoandStartupQualification())
          // Probe before deferred node-pty loading can crash this process; skip when a slot already
          // qualified on this unchanged host or the Rust roan-terminal-host binary passes its probe.
          const rustPtyHost = qualified ? 'ready' : await probeRustPtyHostReadiness()
          if (
            runRoandNativePreflightVerdict({ qualified: rustPtyHost === 'ready', rustPtyHost }) !==
            'ok'
          ) {
            forgetBundledRoandStartupQualification()
          }
          return main()
        })
        .then(confirmBundledRoandStartupQualified)
        .catch(failStartup)
    }
  } catch (error) {
    failStartup(error)
  }
}
