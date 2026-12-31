import type { TuiAgent } from '../../../../../shared/agent-launch/catalog/tui-agent'
import type { NewTabAgentMenuRow } from '../../../../../shared/agent-launch/picker/agent-launch-picker-rows'
import type { AgentLaunchRoutingInput } from '@/lib/agent-session/launch/routing/agent-launch-routing'
import type { UseDetectedAgentsResult } from '@/lib/agent-session/launch/inventory/useDetectedAgents'
import { useRoanAuth } from '@/components/roan/roan-auth-state'
import { canRunRoanNative } from '../../../../../shared/roan/execution-policy'
import { poolProviders } from '../../../../../shared/roan/pool-selection'

export function usePoolAgentMenu(
  input: AgentLaunchRoutingInput,
  local: boolean,
  cwd?: string | null
) {
  const { status, pool } = useRoanAuth()
  if (
    !local ||
    !window.api?.roan ||
    canRunRoanNative(status) ||
    cwd ||
    input.projectExecutionKind === 'ssh' ||
    input.projectRuntime?.status === 'repair-required' ||
    input.projectRuntime?.runtime.kind === 'wsl'
  ) {
    return null
  }
  return pool?.providers ?? poolProviders
}

// A chat provider isn't proof of an installed terminal command. Keep those inventories separate.
export function poolMenuDetection(detection: UseDetectedAgentsResult): UseDetectedAgentsResult {
  return {
    ...detection,
    detectedIds: (detection.detectedIds ?? []).filter((id) => id !== 'claude' && id !== 'codex'),
    detectionFailed: false,
    needsServerUpdate: false,
    isLoading: false
  }
}

export function poolMenuRows(
  providers: readonly TuiAgent[],
  detected: readonly TuiAgent[] | null,
  rows: NewTabAgentMenuRow[],
  preferred?: TuiAgent | 'blank' | null
): NewTabAgentMenuRow[] {
  const chats = [...providers].sort((a, b) => Number(b === preferred) - Number(a === preferred))
  return [
    ...chats.map((agent) => ({ agent, kind: 'chat' as const })),
    ...rows.filter((row) => detected?.includes(row.agent) && row.kind !== 'chat-unavailable')
  ]
}
