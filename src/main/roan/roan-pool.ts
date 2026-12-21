import { poolLaunchEnabled } from '../../shared/roan/pool-selection'
import { loadRoanKey } from './roan-keychain'
import { normalizeRoanBaseUrl, readRoanSettings } from './roan-settings'
import { installPoolReader, type PoolAccount, type PoolProvider } from './roan-pool-launch'

type LatencyResult = { ok: true; firstTextMs: number } | { ok: false; errorMsg: string }

// Only locally authored messages may cross IPC. A server or keychain error can echo credentials.
class PoolAccountError extends Error {}

async function readPoolAccount(
  provider: PoolProvider,
  customCommand = false
): Promise<PoolAccount | null> {
  const settings = readRoanSettings()
  if (!poolLaunchEnabled(settings, provider, customCommand)) {
    return null
  }
  const normalized = normalizeRoanBaseUrl(settings.baseUrl)
  if (!normalized.ok) {
    throw new PoolAccountError('请检查调度中心地址。')
  }
  const baseUrl = normalized.url
  const { key } = await loadRoanKey(baseUrl)
  if (!key) {
    throw new PoolAccountError('请在 AI 账户登录调度中心，或切回系统默认或已有账户。')
  }
  const project = settings.lastProject
  if (project && !/^[\x21-\x7e]+$/.test(project)) {
    throw new PoolAccountError('请在工作台重新选择项目。')
  }
  return { baseUrl, key, ...(project ? { project } : {}) }
}

export function registerRoanPoolAccounts(): void {
  installPoolReader(readPoolAccount)
}

function isTextDelta(line: string, provider: PoolProvider): boolean {
  if (!line.startsWith('data:')) {
    return false
  }
  const data = line.slice(5).trim()
  if (!data || data === '[DONE]') {
    return false
  }
  const frame = JSON.parse(data) as {
    type?: string
    delta?: string | { type?: string; text?: string }
  }
  if (provider === 'codex') {
    return (
      frame.type === 'response.output_text.delta' &&
      typeof frame.delta === 'string' &&
      !!frame.delta.trim()
    )
  }
  return (
    frame.type === 'content_block_delta' &&
    typeof frame.delta === 'object' &&
    frame.delta?.type === 'text_delta' &&
    typeof frame.delta.text === 'string' &&
    !!frame.delta.text.trim()
  )
}

// The scheduler emits a single JSON data line per SSE frame. Chunk boundaries can split UTF-8.
export async function waitForPoolText(
  body: ReadableStream<Uint8Array>,
  provider: PoolProvider
): Promise<boolean> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let pending = ''
  try {
    for (;;) {
      const { value, done } = await reader.read()
      pending += decoder.decode(value, { stream: !done })
      const lines = pending.split('\n')
      pending = done ? '' : (lines.pop() ?? '')
      if (lines.some((line) => isTextDelta(line, provider))) {
        return true
      }
      if (done || pending.length > 1_048_576) {
        return false
      }
    }
  } finally {
    reader.releaseLock()
  }
}

function latencyHttpError(status: number): string {
  switch (status) {
    case 400:
    case 422:
      return '请求参数无效，请在工作台选择可用项目后重试。'
    case 401:
      return '登录凭据无效，请重新网页授权。'
    case 403:
      return '没有调用权限，请检查账户和项目权限。'
    case 404:
      return '未找到算力池接口，请检查调度中心地址和服务版本。'
    case 408:
    case 504:
      return '等待首字超时，请先查看工作台中的任务进度。'
    case 429:
      return '请求过于频繁，请稍后再试。'
    default:
      return status >= 500 ? '算力池服务暂不可用，请稍后再试。' : '调度中心未能处理请求。'
  }
}

export async function measurePoolLatency(provider: PoolProvider): Promise<LatencyResult> {
  if (provider !== 'claude' && provider !== 'codex') {
    return { ok: false, errorMsg: '未知的算力池接口。' }
  }
  let account: PoolAccount | null
  try {
    account = await readPoolAccount(provider)
  } catch (error) {
    return {
      ok: false,
      errorMsg:
        error instanceof PoolAccountError ? error.message : '无法读取算力池账户，请检查系统钥匙串。'
    }
  }
  if (!account) {
    return { ok: false, errorMsg: '请先选择 ROAN 算力池账户。' }
  }
  const claude = provider === 'claude'
  const path = claude ? '/v1/anthropic/v1/messages' : '/v1/openai/responses'
  const prompt = '只回复一个字：好。不要使用工具。'
  const body = JSON.stringify({
    model: 'auto',
    stream: true,
    project: account.project,
    ...(claude
      ? { messages: [{ role: 'user', content: prompt }], max_tokens: 8 }
      : { input: prompt })
  })
  const signal = AbortSignal.timeout(120_000)
  let response: Response | undefined
  try {
    const start = performance.now()
    response = await fetch(account.baseUrl + path, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${account.key}`,
        Accept: 'text/event-stream',
        'Content-Type': 'application/json'
      },
      body,
      redirect: 'error',
      signal
    })
    if (!response.ok) {
      return {
        ok: false,
        errorMsg: `HTTP ${response.status} · ${latencyHttpError(response.status)}`
      }
    }
    if (!response.body || !(await waitForPoolText(response.body, provider))) {
      return { ok: false, errorMsg: '算力池未返回文本，请在工作台查看任务结果。' }
    }
    return { ok: true, firstTextMs: Math.round(performance.now() - start) }
  } catch {
    return {
      ok: false,
      errorMsg: signal.aborted
        ? '等待首字超时，请先查看工作台中的任务进度。'
        : response
          ? '无法读取算力池响应，请在工作台查看任务结果。'
          : '无法连接调度中心，请检查网络和服务器地址。'
    }
  } finally {
    void response?.body?.cancel().catch(() => undefined)
  }
}
