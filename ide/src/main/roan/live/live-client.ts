import { retryLiveStartup, temporarilyUnavailable } from './live-startup-retry'
import { app } from 'electron'
import { createHash, randomUUID } from 'node:crypto'
import { mkdir, readFile, rename, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { poolChatSupport, type PoolChatSupport } from '../../../shared/roan/pool-selection'
import { canUsePoolExecutor } from '../../../shared/roan/execution-policy'
import { schedulerOrigin } from '../../../shared/roan/scheduler-url'
import { agentSessionAttachmentStoreRoot } from '../../native-chat/agent-session-attachments/agent-session-attachment-references'
import { translateMain } from '../../i18n/main-translate'
import { getRoanAuthStatus } from '../roan-auth-status'
import { loadRoanKey } from '../roan-keychain'
import { roanRequest, roanBaseUrl } from '../roan-http'
import { executionSignal, activeExecution } from '../roan-execution-session'
import { liveChannelUrl, liveEffort, liveModelId, type LiveModels } from './live-protocol'
import type { LiveAccess } from './live-source'
import { readResumeInstructions } from './read-history'

function unsupported(): string {
  return translateMain(
    'roan.liveUnsupported',
    'This site does not support live AI chat. Update the site or connect to one that does.'
  )
}

function changed(): Error {
  return new Error(
    translateMain('roan.chatConnectionChangedSendAgain', 'Chat connection changed. Send again.')
  )
}

export async function liveAccess(): Promise<
  LiveAccess & { support: () => Promise<PoolChatSupport> }
> {
  const signal = executionSignal()
  const status = await retryLiveStartup(signal, getRoanAuthStatus, temporarilyUnavailable)
  const baseUrl = schedulerOrigin(status.baseUrl)
  if (!canUsePoolExecutor(status) || !baseUrl) {
    throw new Error(
      status.errorMsg || translateMain('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    )
  }
  const { key } = await loadRoanKey(status.baseUrl)
  if (!key) {
    throw changed()
  }
  const owner = JSON.stringify([baseUrl, status.me?.email, status.me?.name])
  const current = () => {
    if (signal.aborted || activeExecution() || baseUrl !== schedulerOrigin(roanBaseUrl())) {
      throw changed()
    }
  }
  current()
  const check = async () => {
    current()
    const next = await getRoanAuthStatus()
    if (
      !canUsePoolExecutor(next) ||
      owner !== JSON.stringify([schedulerOrigin(next.baseUrl), next.me?.email, next.me?.name])
    ) {
      throw changed()
    }
    current()
  }
  const discover = async () => {
    current()
    const result = await roanRequest<{
      available: boolean
      adapters: LiveModels[]
      reason_text?: string
    }>('GET', '/v1/me/live', { key, baseUrl, timeoutMs: 8000 })
    current()
    return result
  }
  const catalog: LiveAccess['catalog'] = async (adapter) => {
    const result = await retryLiveStartup(signal, discover, temporarilyUnavailable)
    if (result.status === 404) {
      throw new Error(unsupported())
    }
    const data = result.data
    const row =
      Array.isArray(data?.adapters) && data.adapters.find((item) => item?.adapter === adapter)
    if (
      !data?.available ||
      !row ||
      !Array.isArray(row.models) ||
      !row.models.length ||
      !row.models.every((id) => typeof id === 'string' && id.trim().length > 0)
    ) {
      throw new Error(result.errorMsg || data?.reason_text || unsupported())
    }
    return {
      adapter,
      models: row.models,
      default_model: liveModelId(row),
      efforts: Array.isArray(row.efforts)
        ? row.efforts.filter((value) => typeof value === 'string' && value.length > 0)
        : undefined
    }
  }
  const release = async (id: string) => {
    await roanRequest('DELETE', `/v1/live/${encodeURIComponent(id)}`, {
      key,
      baseUrl,
      timeoutMs: 3000
    })
  }
  return {
    check,
    signal,
    catalog,
    async support() {
      const result = await discover()
      return poolChatSupport(result.status, result.data?.adapters)
    },
    release,
    async start({ adapter, sessionId, chatSessionId, resume, model, effort, instructions }) {
      const models = await catalog(adapter)
      const folder = join(app.getPath('userData'), 'example-project')
      const file = (session: string) =>
        join(
          folder,
          createHash('sha256')
            .update(JSON.stringify([owner, adapter, session]))
            .digest('hex')
        )
      const mapping = resume
        ? await readFile(file(resume), 'utf8').catch((error: NodeJS.ErrnoException) => {
            if (error.code !== 'ENOENT') {
              throw error
            }
            return undefined
          })
        : undefined
      const previous = mapping && /^[\w-]{1,200}$/.test(mapping) ? mapping : undefined
      // A live id can be assigned before the first frame reaches the worker. The
      // site retains live turns, but not the local transcript in the instructions.
      const context = resume
        ? readResumeInstructions(
            chatSessionId ?? sessionId,
            adapter,
            instructions ?? '',
            !!previous
          )
        : (instructions ?? '')
      current()
      const body = {
        adapter,
        model: liveModelId(models, model),
        effort: liveEffort(models, effort),
        continue_from: previous,
        idempotency_key: randomUUID()
      }
      const create = () => {
        current()
        return roanRequest<{ id: string; channel: string }>('POST', '/v1/live', {
          key,
          baseUrl,
          body
        })
      }
      const response = await retryLiveStartup(signal, create, temporarilyUnavailable)
      const id = response.data?.id
      if (!response.ok || typeof id !== 'string' || !/^[\w-]{1,200}$/.test(id)) {
        throw new Error(
          response.status === 404 ? unsupported() : response.errorMsg || unsupported()
        )
      }
      try {
        current()
        const channel = liveChannelUrl(baseUrl, id, response.data?.channel).pathname
        await mkdir(folder, { recursive: true, mode: 0o700 })
        const temporary = join(folder, randomUUID())
        await writeFile(temporary, id, { flag: 'wx', mode: 0o600 })
        await rename(temporary, file(sessionId))
        current()
        return {
          id,
          key,
          baseUrl,
          channel,
          ...(adapter === 'claude_code'
            ? { claude: { sessionId, catalog: models, instructions: context } }
            : {
                codex: { instructions: context, catalog: models },
                attachmentRoot: agentSessionAttachmentStoreRoot(app.getPath('userData'))
              })
        }
      } catch (error) {
        await release(id)
        throw error
      }
    }
  }
}
