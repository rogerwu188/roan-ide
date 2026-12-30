import { mkdtemp, rmdir } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  claudeBackgroundArgs,
  claudeTextGenerationToolArgs
} from '../../../shared/text-generation/launch/claude-background-run-isolation'
import { mainProcessState } from '../../startup/main-process-state'
import { managedGenerationBinary } from '../../text-generation/execution/managed-generation-binary'
import { spawnSourceControlAgent } from '../../text-generation/execution/source-control-agent-launch'
import { killSourceControlAgentProcess } from '../../text-generation/execution/source-control-agent-termination'
import {
  readClaudeOAuthCredentials,
  resolveClaudeOAuthCredentialReadOptions
} from '../../rate-limits/providers/claude/claude-oauth-credentials'
import {
  getCodexHomePath,
  readCodexBackendTokens
} from '../../rate-limits/providers/codex/codex-backend-auth'
import { ControllerError } from './mcp'
import { claude, outOfQuota, type Generate } from './planner'

function environment(): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {}
  for (const name of [
    'PATH',
    'PATHEXT',
    'HOME',
    'USERPROFILE',
    'APPDATA',
    'LOCALAPPDATA',
    'SystemRoot',
    'ComSpec',
    'WINDIR',
    'TMPDIR',
    'TEMP',
    'TMP',
    'LANG',
    'LC_ALL',
    'USER',
    'USERNAME',
    'XDG_RUNTIME_DIR',
    'DBUS_SESSION_BUS_ADDRESS',
    'ROAN_BACKGROUND_LAUNCH'
  ]) {
    if (process.env[name]) {
      env[name] = process.env[name]
    }
  }
  return env
}

async function subscription(
  agent: 'claude' | 'codex',
  env: NodeJS.ProcessEnv,
  signal: AbortSignal
): Promise<string[]> {
  const { core } = mainProcessState
  const usage = (await core.rateLimits?.getState())?.[agent]
  const exhausted = [usage?.session, usage?.weekly, usage?.monthly].some(
    (window) =>
      window && window.usedPercent >= 100 && (!window.resetsAt || window.resetsAt > Date.now())
  )
  if (exhausted) {
    throw new ControllerError('QUOTA')
  }
  if (agent === 'claude') {
    const auth = await core.claudeRuntimeAuth?.prepareForClaudeLaunch()
    const credentials = await readClaudeOAuthCredentials(
      resolveClaudeOAuthCredentialReadOptions(auth)
    )
    if (!credentials.token || !credentials.hasSubscriptionRecord) {
      throw new ControllerError('MODEL')
    }
    if (auth?.envPatch.CLAUDE_CONFIG_DIR) {
      env.CLAUDE_CONFIG_DIR = auth.envPatch.CLAUDE_CONFIG_DIR
    }
    return [
      '-p',
      '--no-session-persistence',
      '--output-format',
      'text',
      '--model',
      'sonnet',
      '--setting-sources=',
      '--disable-slash-commands',
      ...claudeTextGenerationToolArgs({ toolFree: true }),
      ...claudeBackgroundArgs()
    ]
  }
  const home = await core.codexRuntimeHome?.prepareForCodexLaunchAsync()
  env.CODEX_HOME = getCodexHomePath(home)
  if (!(await readCodexBackendTokens({ codexHomePath: env.CODEX_HOME }, signal))) {
    throw new ControllerError('MODEL')
  }
  return [
    'exec',
    '--model',
    'gpt-6.3-astra',
    '--sandbox',
    'read-only',
    '--ephemeral',
    '--ignore-user-config',
    '--ignore-rules',
    '--skip-git-repo-check',
    '-c',
    'forced_login_method="chatgpt"',
    '-c',
    'model_provider="openai"',
    '-c',
    'web_search="disabled"',
    '-c',
    'mcp_servers={}',
    '-c',
    'approval_policy="never"',
    ...[
      'plugins',
      'apps',
      'shell_tool',
      'hooks',
      'multi_agent',
      'code_mode',
      'image_generation'
    ].flatMap((feature) => ['-c', `features.${feature}=false`]),
    '-'
  ]
}

// The model gets a single text request over stdin, never the controller transport or its environment.
export const generateWithSubscription: Generate = async (model, prompt, parent) => {
  const signal = AbortSignal.any([parent, AbortSignal.timeout(100_000)])
  signal.throwIfAborted()
  const agent = model === claude ? 'claude' : 'codex'
  const env = environment()
  const args = await subscription(agent, env, signal)
  const cwd = await mkdtemp(join(tmpdir(), 'roan-controller-'))
  try {
    const binary = await managedGenerationBinary(
      agent,
      { binary: agent },
      { kind: 'local', cwd, env },
      true,
      signal
    )
    signal.throwIfAborted()
    return await new Promise<string>((resolve, reject) => {
      const child = spawnSourceControlAgent({
        binary: binary ?? agent,
        args,
        cwd,
        env,
        useCwdForNative: true,
        stdinMode: 'pipe'
      })
      const abort = () => {
        void killSourceControlAgentProcess(child).catch(() => {})
      }
      signal.addEventListener('abort', abort, { once: true })
      let output = ''
      let errors = ''
      child.stdout?.setEncoding('utf8')
      child.stderr?.setEncoding('utf8')
      child.stdout?.on('data', (chunk: string) => {
        if (output.length < 256_000) {
          output += chunk
        }
      })
      child.stderr?.on('data', (chunk: string) => {
        if (errors.length < 64_000) {
          errors += chunk
        }
      })
      child.once('error', () => {
        signal.removeEventListener('abort', abort)
        reject(new ControllerError('MODEL'))
      })
      child.once('close', (code: number | null) => {
        signal.removeEventListener('abort', abort)
        if (code === 0 && !signal.aborted) {
          resolve(output)
        } else {
          reject(new ControllerError(outOfQuota(`${errors}\n${output}`) ? 'QUOTA' : 'MODEL'))
        }
      })
      child.stdin?.on('error', () => {})
      child.stdin?.end(prompt)
    })
  } finally {
    await rmdir(cwd).catch(() => {})
  }
}
