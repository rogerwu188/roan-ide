import { setTimeout as delay } from 'node:timers/promises'
import { mainI18n, translateMain } from '../i18n/main-translate'
import { serviceError, serviceText } from '../../shared/roan/service-copy'
import { modelAdapter, modelGroups, modelSubmitFields } from '../../shared/roan/task-model'
import type { RoanTask } from '../../shared/roan/types'
import type {
  InternalTextGenerationResult,
  TextGenerationOperation
} from '../text-generation/source-control-text-generation-types'
import { CANCELED_GENERATION_RESULT } from '../text-generation/execution/source-control-generation-lanes'
import { SOURCE_CONTROL_GENERATION_TIMEOUT_MS } from '../text-generation/execution/source-control-generation-limits'
import {
  cleanAgentAnswer,
  emptyResultFailure
} from '../text-generation/failures/source-control-agent-failure'
import { cancelTask, getTask, listModels, roanBaseUrl, submitTask } from './roan-client'
import { loadRoanKey, redactKey } from './roan-keychain'

function taskError(task: RoanTask): string {
  const text = (field: string) =>
    serviceText(task, field, mainI18n.language) ||
    serviceText(task.result, field, mainI18n.language)
  const code = text('error_code')
  return (
    text('error_msg') ||
    serviceError(code, translateMain) ||
    code ||
    translateMain('roan.errorFailed', 'Task failed')
  )
}

function taskAnswer({ result, final_text }: RoanTask): string {
  if (typeof result === 'string' && result) {
    return result
  }
  if (
    result &&
    typeof result === 'object' &&
    'final_text' in result &&
    typeof result.final_text === 'string' &&
    result.final_text
  ) {
    return result.final_text
  }
  return final_text || ''
}

export async function generatePoolText(
  agentId: string,
  prompt: string,
  operation: TextGenerationOperation,
  signal: AbortSignal
): Promise<InternalTextGenerationResult> {
  if (agentId !== 'claude' && agentId !== 'codex') {
    return {
      success: false,
      error: translateMain('roan.unsupportedExecutor', 'Unsupported executor')
    }
  }
  const baseUrl = roanBaseUrl()
  const credentials = await loadRoanKey(baseUrl).catch(() => null)
  if (!credentials) {
    return {
      success: false,
      error: translateMain(
        'roan.cantVerifyTheCurrentAccountRightNow',
        'Can’t verify the current account right now'
      )
    }
  }
  const { key } = credentials
  if (!key) {
    return {
      success: false,
      error: translateMain('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    }
  }
  const account = { ...credentials, baseUrl, key }
  const adapter = agentId === 'claude' ? 'claude_code' : 'codex'
  const agentLabel = agentId === 'claude' ? 'Claude' : 'GPT'
  signal.throwIfAborted()
  const models = await listModels(account)
  signal.throwIfAborted()
  if (!models.ok && models.status !== 404) {
    return {
      success: false,
      error:
        models.errorMsg ||
        translateMain('roan.selectedModelUnavailable', 'Selected model unavailable')
    }
  }
  // Older schedulers route by adapter alone.
  const options = modelGroups(models.data)
    .find((group) => group.adapter === adapter)
    ?.options.filter((option) => modelAdapter(option.value) === adapter)
  const model =
    options?.find((option) => /haiku|mini|nano|fast/i.test(option.value)) ?? options?.[0]
  if (model && !model.available) {
    return {
      success: false,
      error: translateMain('roan.selectedModelUnavailable', 'Selected model unavailable')
    }
  }
  const effort = ['minimal', 'low', 'medium'].find((level) => model?.efforts.includes(level))
  const sent = await submitTask(
    { prompt, ...modelSubmitFields(model, effort) },
    { account, adapter, timeoutSeconds: SOURCE_CONTROL_GENERATION_TIMEOUT_MS / 1000 }
  )
  if (!sent.ok || !sent.task) {
    return {
      success: false,
      error:
        sent.errorMsg ||
        translateMain('roan.deliveryNotConfirmedTryAgain', 'Delivery not confirmed. Try again.')
    }
  }
  const id = sent.task.id
  const cancel = () => {
    void cancelTask(id, account).catch(() => undefined)
  }
  // Submission may finish after cancellation. Keep its response so that task is canceled too.
  if (signal.aborted) {
    cancel()
    return CANCELED_GENERATION_RESULT
  }
  signal.addEventListener('abort', cancel, { once: true })
  try {
    let task = sent.task
    while (['queued', 'leased', 'running'].includes(task.status)) {
      if (task !== sent.task) {
        await delay(500, undefined, { signal })
      }
      const result = await getTask(id, account)
      signal.throwIfAborted()
      if (!result.ok || !result.data || result.data.id !== id) {
        cancel()
        return {
          success: false,
          error:
            result.errorMsg ||
            translateMain(
              'roan.cantLoadTaskDetailsTryAgainLater',
              'Can’t load task details. Try again later.'
            )
        }
      }
      task = result.data
    }
    if (task.status === 'cancelled' || task.status === 'canceled') {
      return CANCELED_GENERATION_RESULT
    }
    if (task.status !== 'succeeded') {
      return { success: false, error: redactKey(taskError(task), key) }
    }
    const rawOutput = cleanAgentAnswer(taskAnswer(task), operation)
    return rawOutput
      ? { success: true, rawOutput, agentLabel }
      : { success: false, ...emptyResultFailure(operation, agentLabel) }
  } finally {
    signal.removeEventListener('abort', cancel)
  }
}
