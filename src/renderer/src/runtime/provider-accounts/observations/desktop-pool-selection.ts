import { toast } from 'sonner'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { poolField, poolSelected, type PoolProvider } from '../../../../../shared/roan/pool-selection'

export const poolSelectionChanged = 'roan-pool-selection-changed'

export async function savePoolSelection(provider: PoolProvider, enabled: boolean) {
  const field = poolField(provider)
  const next = await window.api.roan.updateSettings({ [field]: enabled })
  if (next?.[field] !== enabled) {
    throw new Error('未能保存算力池账户选择，请重试。')
  }
  window.dispatchEvent(new Event(poolSelectionChanged))
  toast.info(enabled ? '下次本机聊天将使用算力池 · auto' : '下次本机聊天将使用本地账户', {
    description: '已打开的聊天可能沿用原连接，请新建聊天确认。'
  })
  return next
}

export async function afterLocalAccountSelection(provider: PoolProvider, runtime: 'host' | 'wsl') {
  if (runtime !== 'host' || !window.api?.roan || isWebClientLocation()) {
    return
  }
  try {
    if (poolSelected(await window.api.roan.getSettings(), provider)) {
      await savePoolSelection(provider, false)
    }
  } catch {
    // The provider already switched. Keep its roster and running-session prompts in sync.
    toast.error('本地账户已选，未能确认算力池已关闭。请在 AI 账户核对后再启动聊天。')
    window.dispatchEvent(new Event(poolSelectionChanged))
  }
}
