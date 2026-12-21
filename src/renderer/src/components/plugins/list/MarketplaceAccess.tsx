import { useEffect } from 'react'
import { create } from 'zustand'
import { Switch } from '../../ui/switch'
import { Button } from '../../ui/button'

type Preference = { enabled: boolean | null; saving: boolean; error: string | null }

export const useMarketplacePreference = create<Preference>(() => ({
  enabled: null,
  saving: false,
  error: null
}))

let generation = 0

async function syncPreference(choice?: boolean): Promise<void> {
  if (useMarketplacePreference.getState().saving) {
    return
  }
  const request = ++generation
  const saving = choice !== undefined
  useMarketplacePreference.setState({ saving, error: null })
  try {
    const settings = saving
      ? await window.api.roan.updateSettings({ pluginMarketplaceEnabled: choice })
      : await window.api.roan.getSettings()
    if (generation === request) {
      useMarketplacePreference.setState({
        enabled: settings.pluginMarketplaceEnabled === true,
        saving: false
      })
    }
  } catch {
    if (generation === request) {
      useMarketplacePreference.setState({
        ...(!saving ? { enabled: null } : {}),
        saving: false,
        error: saving ? '保存失败，请重试' : '无法读取插件市场设置'
      })
    }
  }
}

export function MarketplaceAccess({ onBrowse }: { onBrowse?: () => void }): React.JSX.Element {
  const { enabled, saving, error } = useMarketplacePreference()
  useEffect(() => {
    const read = (): void => void syncPreference()
    read()
    window.addEventListener('focus', read)
    return () => window.removeEventListener('focus', read)
  }, [])
  return (
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
      <div className="min-w-0 flex-1 basis-44 text-xs text-foreground">
        插件市场
        <p className="mt-1 text-muted-foreground" role="status">
          {enabled === null
            ? error
              ? ''
              : '正在读取设置…'
            : enabled
              ? 'Orca 第三方目录仅供浏览，不会自动安装。'
              : '未开启。开启后可浏览 Orca 第三方目录，内置功能不受影响。'}
        </p>
        {error ? (
          <p className="text-destructive" role="alert">
            {error}
          </p>
        ) : null}
      </div>
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        {error ? (
          <Button size="xs" variant="outline" onClick={() => void syncPreference()}>
            重新读取
          </Button>
        ) : null}
        {onBrowse ? (
          <Button type="button" size="xs" variant="outline" onClick={onBrowse}>
            查看插件
          </Button>
        ) : null}
        <Switch
          aria-label="插件市场"
          disabled={enabled === null || saving}
          checked={enabled === true}
          onCheckedChange={(next) => void syncPreference(next)}
        />
      </div>
    </div>
  )
}
