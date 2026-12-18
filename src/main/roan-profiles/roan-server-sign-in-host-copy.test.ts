import { afterEach, describe, expect, it, vi } from 'vitest'
import { isRoanAccountApprovalPrompt } from '../../shared/roan-account-server-sign-in'
import { hostCopyEnglish } from '../../shared/host-copy/host-copy'

vi.mock('./roan-account-server-status', () => ({
  readRoanAccountStorage: () => ({ kind: 'os-keychain' }),
  toServerStatus: () => ({ state: 'signed-out' })
}))
vi.mock('./cloud-auth/profile-cloud-auth-config', () => ({
  getRoanCloudAuthConfig: () => ({
    configured: true,
    config: { authorizeEndpoint: 'https://cloud.example.test/authorize', scope: 'openid' }
  })
}))

import { RoanServerSignIn } from './roan-server-sign-in'

const OWNER = 'phone-1'
const POLICY_ERROR = 'Invalid allowedOrgIds value in managed policy.'
let signIn: RoanServerSignIn | null = null

afterEach(() => {
  signIn?.dispose()
  signIn = null
})

async function failedFlowFor(result: Record<string, unknown>) {
  const account = {
    getAuthStatus: vi.fn().mockReturnValue({ state: 'signed-out', activeProfileId: 'p1' }),
    signInWithCode: vi.fn().mockResolvedValue({ auth: {}, ...result }),
    selectOrg: vi.fn(),
    signOut: vi.fn(),
    refreshAuth: vi.fn()
  }
  signIn = new RoanServerSignIn({ account, probe: async () => true })
  const started = signIn.startSignIn(OWNER, 'sign-in')
  const waiting = await signIn.waitSignIn(OWNER, started.flowId, started.revision)
  const prompt = waiting.prompt
  if (!prompt || isRoanAccountApprovalPrompt(prompt)) {
    throw new Error('expected a paste prompt')
  }
  signIn.completeSignIn(OWNER, started.flowId, {
    code: 'code-1',
    state: prompt.state,
    redirectUri: 'https://cloud.example.test/code'
  })
  let flow = waiting
  while (flow.phase !== 'failed') {
    flow = await signIn.waitSignIn(OWNER, started.flowId, flow.revision)
  }
  return flow
}

describe('ROAN IDE account sign-in refusals on the wire', () => {
  it('sends an organization-policy refusal with its code and params beside the same English', async () => {
    const error = hostCopyEnglish('roanAccountOrgPolicyInvalid', { error: POLICY_ERROR })
    const flow = await failedFlowFor({
      status: 'failed',
      error,
      errorCode: 'roanAccountOrgPolicyInvalid',
      errorParams: { error: POLICY_ERROR }
    })
    expect(flow).toMatchObject({
      error:
        'This device has an invalid organization policy (Invalid allowedOrgIds value in managed policy.). Contact your IT administrator.',
      errorCode: 'roanAccountOrgPolicyInvalid',
      errorParams: { error: POLICY_ERROR }
    })
  })

  it('sends the approved-organization refusal with its code and no params', async () => {
    const flow = await failedFlowFor({
      status: 'failed',
      error: hostCopyEnglish('roanAccountOrgNotApproved'),
      errorCode: 'roanAccountOrgNotApproved'
    })
    expect(flow.error).toBe(
      'This device is managed by your organization. Sign in with an account belonging to an approved organization.'
    )
    expect(flow.errorCode).toBe('roanAccountOrgNotApproved')
    expect(flow.errorParams).toBeUndefined()
  })

  it('keeps an uncoded exchange failure as English only', async () => {
    const flow = await failedFlowFor({ status: 'failed', error: 'roan_cloud_request_failed_400' })
    expect(flow.error).toBe(
      "ROAN IDE Cloud didn't accept that code. It may have expired or already been used. Start again."
    )
    expect(flow.errorCode).toBeUndefined()
  })
})
