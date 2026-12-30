import type { RoandManagedRestartResult } from '../../../shared/remote-runtime/roand-lifecycle/roand-managed-runtime'
import {
  roandLaunchSshSessionProbeCommand,
  parseRoandLaunchSshSession,
  recordsRoandLaunchSshSession,
  type RoandLaunchSshSession
} from '../install/roand-launch-ssh-session'
import { withManagedRoandLifecycle } from './roand-managed-lifecycle'
import {
  managedRoandInstallDir,
  managedRoandSlot,
  requireManagedRoandEnvironment,
  requireManagedRoandInfrastructure,
  resolveLinkedRoandContext
} from './roand-managed-runtime-context'
import { resolveRoandRemoteContext } from '../install/roand-remote-context'

import { rebuildRoandManagedTunnel } from './roand-managed-tunnel'
import { wakeStoppedManagedRoand } from './roand-managed-wake'
import { roandSlotDir } from '../activation/roand-recovery-slot'
import { execRoandRemote } from '../install/roand-remote-runtime-control'
import { collectManagedTerminalCensus } from './roand-terminal-census-client'
import { updateTerminalCounts } from '../activation/roand-fenced-stop'
import { stopIdleRoandForRestart } from './roand-idle-restart-stop'
import { englishTranslate } from '../../../shared/i18n/english-translate'
import { getRuntimeDesktopSurface } from '../../runtime/construction/runtime-desktop-surface'

export async function readManagedRoandLaunchSshSession(
  userDataPath: string,
  environmentId: string
): Promise<RoandLaunchSshSession> {
  const { deployment } = await requireManagedRoandEnvironment(userDataPath, environmentId)
  const { connectionManager, targetStore } = requireManagedRoandInfrastructure()
  const target = targetStore.getTarget(deployment.sshTargetId)
  // Background checks must not reconnect hosts the user left.
  const connection =
    target && connectionManager.getState(target.id)?.status === 'connected'
      ? (connectionManager.getConnection(target.id) ?? null)
      : null
  if (!target || !connection) {
    return 'unverifiable'
  }
  const context = await resolveRoandRemoteContext(target, connection)
  if (!recordsRoandLaunchSshSession(context.host)) {
    return 'not-applicable'
  }
  const active = context.activationRecord.active
  if (!active) {
    return 'not-recorded'
  }
  return parseRoandLaunchSshSession(
    await execRoandRemote(
      { conn: context.connection, host: context.host },
      roandLaunchSshSessionProbeCommand(
        context.host,
        managedRoandInstallDir(context, active),
        context.userDataDir
      )
    )
  )
}

/** Restart only without terminals: surviving daemons retain the old SSH-session attribution. */
export async function restartManagedRoandEnvironment(
  userDataPath: string,
  selector: string
): Promise<RoandManagedRestartResult> {
  return await withManagedRoandLifecycle(
    userDataPath,
    selector,
    async ({ environment, deployment }) => {
      const context = await resolveLinkedRoandContext(environment, deployment)
      if (!context.activationRecord.active) {
        const translate = getRuntimeDesktopSurface().translateNotification ?? englishTranslate
        return {
          outcome: 'not-restarted',
          reason: translate(
            'settings.recoverServer.errors.noActivatedServer',
            'This host has no activated ROAN IDE server.'
          )
        }
      }
      const counts = updateTerminalCounts((options) =>
        collectManagedTerminalCensus(
          userDataPath,
          environment,
          context.activationRecord,
          undefined,
          options
        )
      )
      // Reject live terminals before waiting for the host lock.
      const census = await counts.countFirst()
      if (census.liveSessions !== 0) {
        return {
          outcome: 'terminals-running',
          liveSessions: census.liveSessions,
          liveRelays: census.liveRelays
        }
      }
      const slot = managedRoandSlot(context, deployment.remotePort)
      const stopped = await stopIdleRoandForRestart(slot, counts)
      if (stopped.state === 'terminals-running') {
        return {
          outcome: 'terminals-running',
          liveSessions: stopped.liveSessions,
          liveRelays: stopped.liveRelays
        }
      }
      if (stopped.state === 'kept') {
        return { outcome: 'not-restarted', reason: stopped.reason }
      }
      // Wake even when daemon retirement failed: the stopped server cannot serve clients.
      const wake = await wakeStoppedManagedRoand(slot)
      if (wake.outcome !== 'started' && wake.outcome !== 'serving') {
        const translate = getRuntimeDesktopSurface().translateNotification ?? englishTranslate
        return {
          outcome: 'not-restarted',
          reason:
            wake.outcome === 'recovery-refused'
              ? wake.reason
              : translate(
                  'settings.recoverServer.errors.stoppedButDidNotStart',
                  'This host’s ROAN IDE server stopped but did not start again ({{outcome}}); reconnect to start it.',
                  { outcome: wake.outcome }
                )
        }
      }
      // Restart may bind a different port than the existing forward.
      await rebuildRoandManagedTunnel(userDataPath, environment.id)
      const dir = roandSlotDir(slot, stopped.version)
      if (stopped.state === 'daemon-kept') {
        // A retained daemon keeps old attribution, so preserve the warning.
        return { outcome: 'not-restarted', reason: stopped.reason }
      }
      const session = parseRoandLaunchSshSession(
        await execRoandRemote(
          slot,
          roandLaunchSshSessionProbeCommand(slot.host, dir, slot.userDataDir)
        )
      )
      if (session === 'exited') {
        const translate = getRuntimeDesktopSurface().translateNotification ?? englishTranslate
        return {
          outcome: 'not-restarted',
          reason: translate(
            'settings.recoverServer.errors.restartedEndedSshSession',
            'This host’s ROAN IDE server restarted, but its terminals still belong to an SSH session that has ended: its terminal daemon was still running, or this connection opens a new SSH session for each command. Turn on SSH connection reuse for this host if it is off, then restart again.'
          )
        }
      }
      return { outcome: 'restarted', environmentId: environment.id }
    }
  )
}
