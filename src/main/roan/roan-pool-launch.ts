import type { StructuredAgentSessionAcquireInput } from '../native-chat/agent-session-wire/providers/structured-agent-session-adapter'
import type { PoolProvider } from '../../shared/roan/pool-selection'

export type { PoolProvider } from '../../shared/roan/pool-selection'
export type PoolAccount = { baseUrl: string; key: string; project?: string }
type PoolReader = (provider: PoolProvider, customCommand: boolean) => Promise<PoolAccount | null>

// Only the desktop IPC owner installs a reader. Remote hosts and the daemon have no keychain access.
let readPoolAccount: PoolReader | undefined
export const poolConnections = new WeakSet<object>()

export function installPoolReader(reader: PoolReader): void {
  readPoolAccount = reader
}

export async function desktopPoolAccount(
  provider: PoolProvider,
  input: Pick<StructuredAgentSessionAcquireInput, 'launch'>,
  customCommand: boolean
): Promise<PoolAccount | null> {
  const location = input.launch?.location
  if (!readPoolAccount || location?.executionHostId !== 'local' || location.wslDistro !== null) {
    return null
  }
  const account = await readPoolAccount(provider, customCommand)
  return customCommand ? null : account
}

type LaunchEnv = { env?: Record<string, string>; envToDelete?: readonly string[] }

function poolEnv(launch: LaunchEnv, patch: Record<string, string>, remove: string[]) {
  const env = { ...launch.env }
  for (const name of Object.keys(env)) {
    const normalized = name.toUpperCase()
    if (Object.hasOwn(patch, normalized) || remove.includes(normalized)) {
      delete env[name]
    }
  }
  return {
    env: Object.assign(env, patch),
    envToDelete: [
      ...(launch.envToDelete ?? []).filter((key) => !Object.hasOwn(patch, key.toUpperCase())),
      ...remove
    ]
  }
}

export function claudePoolEnv(launch: LaunchEnv, account: PoolAccount) {
  return poolEnv(
    launch,
    {
      ANTHROPIC_BASE_URL: `${account.baseUrl}/v1/anthropic`,
      ANTHROPIC_AUTH_TOKEN: account.key,
      ANTHROPIC_MODEL: 'auto',
      ANTHROPIC_CUSTOM_HEADERS: account.project ? `X-Roan-Project: ${account.project}` : '',
      CLAUDE_CODE_SUBPROCESS_ENV_SCRUB: '1'
    },
    [
      'ANTHROPIC_API_KEY',
      'CLAUDE_CODE_OAUTH_TOKEN',
      'CLAUDE_CODE_USE_BEDROCK',
      'CLAUDE_CODE_USE_VERTEX',
      'CLAUDE_CODE_USE_FOUNDRY',
      'ROAN_TEST_KEY'
    ]
  )
}

export function codexPoolLaunch(launch: LaunchEnv & { args: string[] }, account: PoolAccount) {
  const url = `${account.baseUrl}/v1/openai`
  const provider = [
    'name="ROAN"',
    `base_url=${JSON.stringify(url)}`,
    'env_key="ROAN_POOL_API_KEY"',
    'wire_api="responses"',
    'requires_openai_auth=false',
    'supports_websockets=false',
    ...(account.project
      ? [`http_headers={"X-Roan-Project"=${JSON.stringify(account.project)}}`]
      : [])
  ]
  const args = [
    ...launch.args.slice(0, -1),
    '-c',
    'model_provider="roan"',
    '-c',
    `model_providers.roan={${provider.join(',')}}`,
    '-c',
    'model="auto"',
    'app-server'
  ]
  return {
    args,
    ...poolEnv(launch, { ROAN_POOL_API_KEY: account.key }, [
      'OPENAI_API_KEY',
      'OPENAI_BASE_URL',
      'CODEX_API_KEY',
      'ROAN_TEST_KEY'
    ])
  }
}
