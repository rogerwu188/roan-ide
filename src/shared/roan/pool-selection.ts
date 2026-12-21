import type { RoanSettings } from './types'

export type PoolProvider = 'claude' | 'codex'

export function poolField(provider: PoolProvider) {
  return provider === 'claude' ? 'roanPoolClaudeEnabled' : 'roanPoolCodexEnabled'
}

export function poolSelected(settings: Partial<RoanSettings>, provider: PoolProvider): boolean {
  return settings[poolField(provider)] === true
}

export function poolLaunchEnabled(
  settings: Partial<RoanSettings>,
  provider: PoolProvider,
  customCommand: boolean
): boolean {
  if (!poolSelected(settings, provider)) {
    return false
  }
  if (customCommand) {
    const name = provider === 'claude' ? 'Claude' : 'Codex'
    throw new Error(
      `自定义命令不注入算力池凭据。请在设置 → 智能体 → ${name} 重置命令，或在 AI 账户切回系统默认或已有账户，然后新建聊天。`
    )
  }
  return true
}
