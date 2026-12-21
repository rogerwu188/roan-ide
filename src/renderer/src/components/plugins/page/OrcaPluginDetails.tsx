import { useState } from 'react'
import { Button } from '../../ui/button'
import type { PluginListEntry } from '../list/plugin-list-entries'
import { pluginReadmePageUrl } from '../../../../../shared/plugins/catalog/plugin-repository-link'
import { OFFICIAL_MARKETPLACE_GIT_SOURCE } from '../../../../../shared/plugins/catalog/plugin-marketplace'

export function OrcaPluginDetails({
  entry,
  onBack
}: {
  entry: PluginListEntry
  onBack: () => void
}): React.JSX.Element {
  const [failed, setFailed] = useState(false)
  const release = entry.listing?.release
  const url =
    release &&
    pluginReadmePageUrl({
      gitUrl: OFFICIAL_MARKETPLACE_GIT_SOURCE.url,
      commit: release.commit,
      path: entry.listing?.source.path
    })
  return (
    <section className="min-w-0 space-y-3 break-words text-sm text-foreground">
      <Button size="sm" variant="outline" onClick={onBack}>
        返回插件
      </Button>
      <h2 className="text-base font-semibold">{entry.name}</h2>
      <p className="text-xs text-muted-foreground">
        Orca 第三方目录 · {entry.pluginKey} · {entry.version}
      </p>
      <p>{entry.description}</p>
      <p className="text-xs text-muted-foreground">
        仅供浏览。此插件面向 Orca {release?.minimumRoan} 及以上版本，清单与 ROAN 不兼容。
      </p>
      {entry.listing?.blockedByKillList ? (
        <p className="text-xs text-destructive">此插件已被禁用</p>
      ) : url ? (
        <Button
          variant="outline"
          size="sm"
          onClick={() => void window.api.shell.openUrl(url).catch(() => setFailed(true))}
        >
          在 GitHub 查看源码
        </Button>
      ) : null}
      {failed ? (
        <p role="alert" className="text-xs text-destructive">
          无法打开 GitHub
        </p>
      ) : null}
    </section>
  )
}
