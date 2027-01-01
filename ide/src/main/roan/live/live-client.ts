import { checkLiveQuota } from './live-quota'
import { retryLiveStartup, temporarilyUnavailable } from './live-startup-retry'
import { app } from 'electron'
import { randomUUID } from 'node:crypto'
import { mkdir, readFile, rename, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { poolChatSupport, type PoolChatSupport } from '../../../shared/roan/pool-selection'
import { canUsePoolExecutor } from '../../../shared/roan/execution-policy'
import { schedulerOrigin } from '../../../shared/roan/scheduler-url'
import { agentSessionAttachmentStoreRoot } from '../../native-chat/agent-session-attachments/agent-session-attachment-references'
import { mainI18n, translateMain } from '../../i18n/main-translate'
import { getRoanAuthStatus } from '../roan-auth-status'
import { bindLiveSite, liveMapping } from './live-site'
import { siteCredential } from '../roan-service-site'
import { roanRequest } from '../roan-http'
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
  const testKey = process.env.ROAN_TEST_KEY
  const status = await retryLiveStartup(signal, getRoanAuthStatus, temporarilyUnavailable)
  const baseUrl = schedulerOrigin(status.baseUrl)
  if (!canUsePoolExecutor(status) || !baseUrl) {
    throw new Error(
      status.errorMsg || translateMain('roan.signInToROANOSFirst', 'Sign in to ROAN OS first')
    )
  }
  const login = await siteCredential(baseUrl, 'pool')
  if (
    !login ||
    testKey !== process.env.ROAN_TEST_KEY ||
    (login.owner !== undefined && login.owner !== status.reviewOwner)
  ) {
    throw new Error('ROAN_ACCOUNT_CHANGED')
  }
  const { key } = login
  const owner = JSON.stringify([baseUrl, status.me?.email, status.me?.name])
  const current = () => {
    login.assertCurrent()
    if (signal.aborted || activeExecution()) {
      throw changed()
    }
  }
  current()
  const check = async () => {
    current()
    const next = await getRoanAuthStatus()
    current()
    if (!canUsePoolExecutor(next)) {
      throw changed()
    }
    if (owner !== JSON.stringify([schedulerOrigin(next.baseUrl), next.me?.email, next.me?.name])) {
      throw new Error('ROAN_ACCOUNT_CHANGED')
    }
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
    checkLiveQuota(result)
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
      await bindLiveSite(chatSessionId ?? sessionId, resume, status)
      current()
      const file = (session: string) => liveMapping(owner, adapter, session)
      const stored = resume
        ? await readFile(file(resume), 'utf8').catch((error: NodeJS.ErrnoException) => {
            if (error.code !== 'ENOENT') {
              throw error
            }
            return undefined
          })
        : undefined
      // Until Claude produces output, keep the last usable history. Empty means a new chat,
      // missing means a local transcript whose history still needs importing.
      const pending = stored?.match(/^\?[\w-]{1,200}:([\w-]{0,200})$/)
      const mapping = pending ? pending[1] : stored
      const previous = mapping && /^[\w-]{1,200}$/.test(mapping) ? mapping : undefined
      // A live id can be assigned before the first frame reaches the worker. The
      // site retains live turns, but not the local transcript in the instructions.
      const context =
        resume && mapping !== ''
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
        current()
        checkLiveQuota(response)
        throw new Error(
          response.status === 404 ? unsupported() : response.errorMsg || unsupported()
        )
      }
      try {
        current()
        const channel = liveChannelUrl(baseUrl, id, response.data?.channel).pathname
        await mkdir(folder, { recursive: true, mode: 0o700 })
        const save = async (value: string) => {
          const temporary = join(folder, randomUUID())
          await writeFile(temporary, value, { flag: 'wx', mode: 0o600 })
          await rename(temporary, file(sessionId))
        }
        const provisional = adapter === 'claude_code' ? `?${id}:${previous ?? ''}` : undefined
        const importing = resume && mapping === undefined
        if (!provisional || !importing) {
          await save(provisional ?? id)
        }
        const confirmClaude = async () => {
          current()
          if (importing || (await readFile(file(sessionId), 'utf8')) === provisional) {
            await save(id)
          }
        }
        current()
        return {
          id,
          key,
          baseUrl,
          channel,
          language: mainI18n.language,
          ...(adapter === 'claude_code'
            ? { confirmClaude, claude: { sessionId, catalog: models, instructions: context } }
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
