import { translateMain } from '../i18n/main-translate'
import { dialog } from 'electron'
import { canRunRoanNative } from '../../shared/roan/execution-policy'
import type { PoolProvider } from '../../shared/roan/pool-selection'
import { getRoanAuthStatus } from './roan-auth-status'
import { activeExecution, nativeDisabledMessage } from './roan-execution-session'

async function confirmPersonalAccount(): Promise<boolean> {
  if (process.env.ROAN_BACKGROUND_LAUNCH === '1') {
    return false
  }
  const result = await dialog.showMessageBox({
    type: 'warning',
    title: translateMain('roan.confirmPersonalAccountUse', 'Confirm personal account use'),
    message: translateMain(
      'roan.allowYourPersonalAIAccountAndQuotaFor',
      'Allow your personal AI account and quota for this session?'
    ),
    detail: translateMain(
      'roan.theAgentCanReadAndWriteFilesAnd',
      'The agent can read and write files and run commands locally or over SSH. Your personal account on that host will be charged. Cancel to prevent startup.'
    ),
    buttons: [
      translateMain('roan.cancel', 'Cancel'),
      translateMain('roan.allowPersonalQuota', 'Allow personal quota')
    ],
    defaultId: 0,
    cancelId: 0,
    noLink: true
  })
  return result.response === 1
}

export async function requireRoanNativeExecution(
  channel: PoolProvider | 'personal' | 'session' = 'personal',
  confirm = confirmPersonalAccount
): Promise<() => Promise<void>> {
  const session = activeExecution()
  if (!session) {
    throw new Error(nativeDisabledMessage())
  }
  const verify = async () => {
    if (activeExecution() !== session) {
      throw new Error(nativeDisabledMessage())
    }
    const status = await getRoanAuthStatus()
    if (activeExecution() !== session || !canRunRoanNative(status)) {
      throw new Error(nativeDisabledMessage())
    }
  }
  await verify()
  if (channel !== 'session') {
    const confirmation = (session.confirmed ??= confirm().then(async (accepted) => {
      if (accepted) {
        await verify()
      }
      return accepted
    }))
    try {
      if (!(await confirmation)) {
        throw new Error(
          translateMain('roan.personalAccountUseCanceled', 'Personal account use canceled.')
        )
      }
    } catch (error) {
      if (session.confirmed === confirmation) {
        session.confirmed = undefined
      }
      throw error
    }
  }
  if (activeExecution() !== session) {
    throw new Error(nativeDisabledMessage())
  }
  return verify
}
