import { translate } from '@/i18n/i18n'
import { useAppStore } from '@/store/index'
import {
  selectFolderWorkspaces,
  selectWorktreesByRepo
} from '@/store/workspaces/catalog/workspace-record-fields'
import {
  readRuntimeStatuses,
  runtimeHostStatusEntry
} from '@/store/slices/runtime-status/views/runtime-status-owner'
import {
  recordedWorkspaceOwner,
  workspaceIsProvenLocal
} from '@/lib/workspace/ownership/recorded-workspace-owner'
import { getConnectionIdFromState } from '@/lib/workspace/ownership/connection-owner-resolution'
import {
  activateAndRevealFolderWorkspaceWithOutcome,
  activateAndRevealWorktreeWithOutcome
} from '@/lib/workspace/activation/worktree-activation'
import {
  buildRouteInputForStatuses,
  worktreeLaunchWorkspace
} from '@/lib/agent-session/launch/routing/agent-launch-route-input'
import { structuredAgentLaunchSupported } from '@/lib/agent-session/launch/routing/agent-launch-routing'
import { admitStructuredLaunchOnHost } from '@/lib/agent-session/launch/structured-agent-session-host-admission'
import { startStructuredAgentLaunch } from '@/lib/agent-session/launch/structured-agent-session-launch'
import { ensureLocalRuntimeCapabilities } from '@/runtime/hosts/capabilities/local-runtime-capabilities'
import { chatProviderAgents } from '@/runtime/native-chat/agent-catalogs/chat-provider-agents'
import {
  resolveStructuredAgentSessionOwner,
  structuredAgentSessionTargetForHost
} from '@/runtime/native-chat/session-ownership/structured-agent-session-owner'
import { toRuntimeWorktreeSelector } from '@/runtime/rpc/targets/runtime-worktree-selector'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'
import { getFolderWorkspaceWorktree } from '../../../../shared/folder-workspaces/folder-workspace-worktree'
import { parseExecutionHostId } from '../../../../shared/execution-host/execution-host'
import { classifyRuntimeEnvironmentHost } from '../../../../shared/remote-runtime/host-catalog/runtime-environment-host-kind'
import { getRuntimeSshAccess } from '../../../../shared/remote-runtime/host-catalog/runtime-environments'
import { runtimeHostConnectionStateForEntry } from '../../../../shared/remote-runtime/host-status/runtime-host-connection-state'
import { structuredLaunchSeedOptions } from '../../../../shared/native-chat/input/session-options/native-chat-session-option-defaults'
import { isTuiAgentEnabled } from '../../../../shared/agent-launch/catalog/tui-agent-selection'
import type { TuiAgent } from '../../../../shared/agent-launch/catalog/tui-agent'
import type { Worktree } from '../../../../shared/worktree/types'
import {
  handoff,
  sameDestination,
  type CheckedTarget,
  type Destination,
  type NativeMode,
  type Outcome
} from './execution-target'

function destination(row: Worktree, mode: NativeMode, folderId?: string): Destination | null {
  const state = useAppStore.getState()
  if (
    !row.path?.trim() ||
    row.isArchived ||
    row.isBare ||
    row.removing ||
    row.prunable ||
    row.removalError ||
    getConnectionIdFromState(state, row.id) !== null
  )
    return null
  const hostId = recordedWorkspaceOwner(state, row.id)
  if (!hostId || hostId !== resolveStructuredAgentSessionOwner(state, row.id)) return null
  const owner = parseExecutionHostId(hostId)
  const base = { mode, hostId, workspace: row.id, path: row.path, folderId }
  const identity = [row.instanceId, row.repoId, row.projectId, row.projectHostSetupId]
  if (mode === 'local') {
    if (
      owner?.kind !== 'local' ||
      row.runtimeOwnerEnvironmentId ||
      !workspaceIsProvenLocal(state, row.id) ||
      (row.hostId && row.hostId !== 'local')
    )
      return null
    return {
      ...base,
      host: translate('roan.thisComputer', 'This computer'),
      generation: JSON.stringify(identity)
    }
  }
  // Direct SSH relays have no structured session RPC. Only the paired runtime
  // owning this exact workspace can admit and create a native chat.
  if (owner?.kind !== 'runtime' || !state.runtimeEnvironmentCatalogHydrated) return null
  const env = state.runtimeEnvironments.find((e) => e.id === owner.environmentId)
  if (
    !env ||
    classifyRuntimeEnvironmentHost(env).kind !== 'ssh' ||
    (row.runtimeOwnerEnvironmentId && row.runtimeOwnerEnvironmentId !== env.id)
  )
    return null
  const link = getRuntimeSshAccess(env)
  const status = runtimeHostStatusEntry(readRuntimeStatuses(), env.id)
  if (!link || !status?.status || runtimeHostConnectionStateForEntry(status) !== 'connected')
    return null
  const label = state.sshTargetLabels.get(link.sshTargetId)
  return {
    ...base,
    host: [env.name, label, env.id].filter(Boolean).join(' · '),
    generation: JSON.stringify([
      ...identity,
      env.id,
      env.pairingRevision,
      link.sshTargetId,
      link.sshTargetGeneration,
      status.status.runtimeId,
      status.connectionGeneration
    ])
  }
}

export function destinations(mode: NativeMode): Destination[] {
  const state = useAppStore.getState()
  const rows: Destination[] = []
  for (const group of Object.values(selectWorktreesByRepo(state))) {
    for (const row of group) {
      const entry = destination(row, mode)
      if (entry) rows.push(entry)
    }
  }
  for (const folder of selectFolderWorkspaces(state)) {
    if (folder.connectionId) continue
    const entry = destination(getFolderWorkspaceWorktree(folder), mode, folder.id)
    if (entry) rows.push(entry)
  }
  return rows
}

function matches(target: Destination): boolean {
  const rows = destinations(target.mode).filter((row) => row.workspace === target.workspace)
  return rows.length === 1 && sameDestination(target, rows[0])
}

export function agents(target: Destination): TuiAgent[] {
  const state = useAppStore.getState()
  const statuses = readRuntimeStatuses()
  return chatProviderAgents(target.hostId, statuses).filter((agent) => {
    if (!isTuiAgentEnabled(agent, state.settings?.disabledTuiAgents)) return false
    const route = buildRouteInputForStatuses(state, statuses, {
      agent,
      workspace: worktreeLaunchWorkspace(target.workspace),
      preferredSurface: 'chat'
    })
    return route.executionHostId === target.hostId && structuredAgentLaunchSupported(route)
  })
}

export async function list(mode: NativeMode): Promise<Destination[]> {
  if (mode === 'local') await ensureLocalRuntimeCapabilities()
  return destinations(mode)
}

async function probe(target: Destination, agent: TuiAgent) {
  const host = structuredAgentSessionTargetForHost(target.hostId)
  if (!host || !matches(target) || !agents(target).includes(agent)) return null
  const result = await admitStructuredLaunchOnHost(
    host,
    toRuntimeWorktreeSelector(target.workspace),
    agent
  )
  if (result.kind !== 'admitted' || !matches(target)) return null
  const seed =
    target.mode === 'local'
      ? structuredLaunchSeedOptions(useAppStore.getState().settings, agent)
      : result.seedOptions
  return { ...target, agent, model: seed?.model, seed }
}

export async function check(target: Destination, agent: TuiAgent): Promise<CheckedTarget | null> {
  const result = await probe(target, agent)
  return result && { ...target, agent, model: result.model }
}

export async function launch(
  target: CheckedTarget,
  prompt: string,
  asDraft: boolean,
  current: () => boolean
): Promise<Outcome> {
  let seed: Readonly<Record<string, string>> | undefined
  let activated = false
  const active = () => {
    const state = useAppStore.getState()
    return (
      state.activeWorktreeId === target.workspace &&
      state.activeWorkspaceExecutionHostId === target.hostId
    )
  }
  return handoff(target, {
    current,
    matches: () =>
      matches(target) && agents(target).includes(target.agent) && (!activated || active()),
    check: async () => {
      const result = await probe(target, target.agent)
      seed = result?.seed
      return result
    },
    activate: () => {
      const options = { executionHostId: target.hostId, providesInitialSurface: true }
      const result = target.folderId
        ? activateAndRevealFolderWorkspaceWithOutcome(target.folderId, options)
        : activateAndRevealWorktreeWithOutcome(target.workspace, options)
      activated = 'opened' in result
      return activated && active()
    },
    start: async (beforeCreate) => {
      const opened = startStructuredAgentLaunch(target.workspace, target.agent, {
        executionHostId: target.hostId,
        requestId: createNonSecureContextUuid(),
        activate: true,
        hostSeedOptions: seed,
        prompt,
        promptDelivery: asDraft ? 'draft' : 'auto-submit',
        promptKeptByCaller: true,
        beforeCreate
      })
      const [receipt, delivery] = await Promise.all([
        opened.launchResult,
        opened.promptDeliveryResult
      ])
      if (
        opened.joined ||
        opened.executionHostId !== target.hostId ||
        receipt.sessionId !== opened.sessionId
      )
        return 'unknown'
      if (asDraft) return 'draft'
      if (delivery?.delivered) return 'sent'
      if (delivery?.inComposer) return 'draft'
      return !delivery || delivery.unconfirmed || delivery.recipientOwned ? 'unknown' : 'failed'
    }
  })
}
