import {
  agentSessionFailureFact,
  providerDiagnostic
} from '../../../shared/agent-session/failures/agent-session-failure'
import { quotaRejection } from '../../../shared/roan/member-quota'
import { AgentSessionAcquisitionRefusal } from '../../native-chat/agent-session-wire/providers/structured-agent-session-adapter-errors'
import { findInErrorChain } from '../../provider-process/provider-error-chain'

class MemberQuotaRefusal extends AgentSessionAcquisitionRefusal {}

export function checkLiveQuota(response: Parameters<typeof quotaRejection>[0]) {
  const message = quotaRejection(response)
  if (message) {
    throw new MemberQuotaRefusal(message, 'providerRejected')
  }
}

export function quotaFailure(message: string) {
  return agentSessionFailureFact('providerRejected', {
    detail: providerDiagnostic(message, 'person'),
    memberQuota: true,
    neverReachedAgent: true,
    startFinal: true
  })
}

export function liveQuotaFailure(error: unknown) {
  return findInErrorChain(error, (cause) =>
    cause instanceof MemberQuotaRefusal ? quotaFailure(cause.message) : undefined
  )
}
