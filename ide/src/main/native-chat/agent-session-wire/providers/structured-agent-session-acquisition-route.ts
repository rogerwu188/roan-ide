import { trackLiveGeneration } from '../../../roan/live/live-site-exit'
import { updateLiveCatalog } from '../../../roan/live/live-wait'
import { liveQuotaFailure } from '../../../roan/live/live-quota'
import { AgentSessionOptionRejectedError } from '../options/structured-agent-session-option-error'
import { liveEffort, liveModelId, type LiveModels } from '../../../roan/live/live-protocol'
import { usesPool, withLiveSource } from '../../../roan/live/live-source'
import { translateMain } from '../../../i18n/main-translate'
import { guardRoanAcquisition } from '../../../roan/roan-native-guard'
import './structured-agent-session-adapter'
import { AgentSessionAcquisitionRootExitObservedError } from '../acquisition/structured-agent-session-acquisition-errors'
import { stopAgentSessionProviderRoot } from '../termination/structured-agent-session-provider-exit-proof'
import type { StructuredAgentSessionAcquisitionReceipt } from '../startup/structured-agent-session-startup-attempt-contract'
import type { StructuredAgentRegistration } from './structured-agent-registry'
import type {
  StructuredAgentSessionAcquireInput,
  StructuredAgentSessionAdapter
} from './structured-agent-session-adapter'

export type SessionRoute = {
  registration: StructuredAgentRegistration
  revalidate?: () => Promise<void>
  live?: {
    catalog: LiveModels
    refresh?: () => Promise<LiveModels>
    launchModel?: string
    launchEffort?: string
  }
  state: 'acquiring' | 'live' | 'stopped' | 'kill-delivered'
  acquisition?: StructuredAgentSessionAcquisitionReceipt
}

/** The route retains the actual startup identity until its exit is durably acknowledged. */
export async function acquireSessionRoute(
  input: StructuredAgentSessionAcquireInput,
  registration: StructuredAgentRegistration,
  routes: Map<string, SessionRoute>,
  isClosed: () => boolean
) {
  const route: SessionRoute = {
    registration,
    state: 'acquiring',
    ...(input.attemptId && input.launch
      ? {
          acquisition: {
            attemptId: input.attemptId,
            fence: input.fence,
            spawnToken: input.spawnToken,
            location: input.launch.location
          }
        }
      : {})
  }
  routes.set(input.identity.sessionId, route)
  try {
    const local =
      input.launch?.location.executionHostId === 'local' && input.launch.location.wslDistro === null
    const source = local && usesPool(input.identity.agent) ? input.identity.agent : null
    const permission = guardRoanAcquisition(input.identity.agent, input.launch?.location)
    if (permission) {
      route.revalidate = await permission
      if (isClosed() || routes.get(input.identity.sessionId) !== route) {
        throw new Error('structured session adapter router is closed')
      }
    }
    let liveSignal: AbortSignal | undefined
    const acquired = await withLiveSource(
      source,
      () =>
        registration.adapter.acquire({
          ...input,
          onSpawned: async (process) => {
            if (route.acquisition) {
              route.acquisition.process = process
            }
            await input.onSpawned?.(process)
          }
        }),
      (catalog, refresh, launch, signal) => {
        liveSignal = signal
        route.live = { catalog, refresh, launchModel: launch.model, launchEffort: launch.effort }
      }
    )
    if (liveSignal)
      trackLiveGeneration(input.identity.sessionId, acquired.acquisitionGeneration, liveSignal)
    if (route.acquisition) {
      route.acquisition.process = acquired.process
    }
    if (isClosed()) {
      throw new Error('structured session adapter router is closed')
    }
    route.state = 'live'
    return acquired
  } catch (error) {
    if (
      routes.get(input.identity.sessionId) === route &&
      !registration.adapter.hasOwnedAcquisition?.(input.identity.sessionId)
    ) {
      routes.delete(input.identity.sessionId)
    }
    throw error
  }
}

export function dispatchSessionRoute(
  routes: Map<string, SessionRoute>,
  owner: (id: string) => StructuredAgentSessionAdapter
): StructuredAgentSessionAdapter['dispatch'] {
  return async (input) => {
    const route = routes.get(input.sessionId)
    const live = route?.live
    if (route?.revalidate || live?.refresh) {
      try {
        await route?.revalidate?.()
        if (live?.refresh) {
          live.catalog = await live.refresh()
        }
      } catch (error) {
        // Nothing has reached the provider. Keep this submission available to resend.
        throw new AgentSessionOptionRejectedError(error, 'optionRejected', liveQuotaFailure(error))
      }
      input.signal?.throwIfAborted()
      if (route !== routes.get(input.sessionId)) {
        throw new AgentSessionOptionRejectedError(
          translateMain(
            'roan.chatConnectionChangedSendAgain',
            'Chat connection changed. Send again.'
          )
        )
      }
    }
    const adapter = owner(input.sessionId)
    if (!live) {
      return adapter.dispatch(input)
    }
    const { catalog } = live
    updateLiveCatalog(input.sessionId, catalog)
    const selected = input.executionOptions?.model ?? live.launchModel
    const requested = [selected, input.savedModel].find(
      (id) => id && id !== 'default' && !catalog.models.includes(id)
    )
    const effort = input.executionOptions?.effort ?? live.launchEffort ?? input.savedEffort
    const resetLiveEffort = effort && !liveEffort(catalog, effort) ? effort : undefined
    const model = liveModelId(catalog, selected ?? input.savedModel)
    const choices = { ...input.executionOptions }
    if ((requested || resetLiveEffort) && model) {
      choices.model = model
    }
    if (resetLiveEffort) {
      delete choices.effort
    }
    const outcome = await adapter.dispatch(
      requested || resetLiveEffort ? { ...input, executionOptions: choices } : input
    )
    if (outcome.state !== 'admitted' && outcome.state !== 'accepted') {
      return outcome
    }
    delete live.launchModel
    delete live.launchEffort
    if (
      (!requested && !resetLiveEffort) ||
      (outcome.state === 'accepted' && outcome.answeredInTurn)
    ) {
      return outcome
    }
    const ran = outcome.ranOptions?.model
    const actual = ran && catalog.models.includes(ran) ? ran : model
    const ranOptions: Record<string, string> = {
      ...outcome.ranOptions,
      ...(actual ? { model: actual } : {})
    }
    if (resetLiveEffort) {
      delete ranOptions.effort
    }
    return { ...outcome, ranOptions, replacedLiveModel: requested, resetLiveEffort }
  }
}

/** Releases only the actual routed acquisition, retaining its observed exit until acknowledged. */
export async function releaseSessionRoute(
  input: { sessionId: string },
  routes: Map<string, SessionRoute>,
  adapters: () => StructuredAgentSessionAdapter[]
): Promise<boolean> {
  const route = routes.get(input.sessionId)
  if (route) {
    if (
      route.state !== 'stopped' &&
      route.state !== 'kill-delivered' &&
      !route.registration.adapter.hasOwnedAcquisition?.(input.sessionId)
    ) {
      if (routes.get(input.sessionId) === route) {
        routes.delete(input.sessionId)
      }
      return false
    }
    try {
      return await stopSessionRoute(route, () =>
        route.registration.adapter.releaseAcquisition?.(input)
      )
    } catch (error) {
      if (
        routes.get(input.sessionId) === route &&
        route.state !== 'stopped' &&
        route.state !== 'kill-delivered' &&
        !route.registration.adapter.hasOwnedAcquisition?.(input.sessionId)
      ) {
        routes.delete(input.sessionId)
      }
      throw error
    }
  }
  let released = false
  for (const candidate of adapters()) {
    released = (await candidate.releaseAcquisition?.(input)) === true || released
  }
  return released
}

/** Retain the terminal writer evidence until the host durably acknowledges release. */
export async function stopSessionRoute(
  route: SessionRoute,
  stop: () => Promise<boolean> | undefined
): Promise<boolean> {
  if (route.state === 'kill-delivered') {
    throw new AgentSessionAcquisitionRootExitObservedError(
      new Error('provider writer killed'),
      'kill-delivered'
    )
  }
  if (route.state === 'stopped') {
    return true
  }
  let exitReport: Error | undefined
  const stopped = await stopAgentSessionProviderRoot(
    () => stop() ?? Promise.resolve(false),
    (error) => {
      exitReport = error
    }
  )
  if (stopped) {
    route.state = stopped === 'kill-delivered' ? stopped : 'stopped'
  }
  if (exitReport) {
    throw exitReport
  }
  return !!stopped
}

export function routeSupportsTurnInterrupt(
  adapter: StructuredAgentSessionAdapter | undefined,
  sessionId: string,
  agent?: string
): boolean {
  if (!adapter?.interruptTurn) {
    return false
  }
  return adapter.supportsTurnInterrupt?.(sessionId, agent) ?? true
}

export function routeInterruptTurn(
  adapter: StructuredAgentSessionAdapter | null,
  input: Parameters<NonNullable<StructuredAgentSessionAdapter['interruptTurn']>>[0]
): ReturnType<NonNullable<StructuredAgentSessionAdapter['interruptTurn']>> {
  return (
    adapter?.interruptTurn?.(input) ??
    Promise.resolve({ cancelled: false, refusal: { turnNotRunning: true } })
  )
}

export function acknowledgeSessionRouteRelease(
  routes: Map<string, SessionRoute>,
  stoppedAcquisition: (sessionId: string) => StructuredAgentSessionAcquisitionReceipt | undefined,
  sessionId: string,
  acquisition?: StructuredAgentSessionAcquisitionReceipt
): void {
  if (!acquisition || stoppedAcquisition(sessionId) === acquisition) {
    routes.get(sessionId)?.registration.adapter.acknowledgeSessionRelease?.(sessionId, acquisition)
    routes.delete(sessionId)
  }
}
