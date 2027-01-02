import { useEffect, useState } from 'react'
import { callRuntimeRpc } from '@/runtime/rpc/calls/runtime-rpc-call'
export function useEnclosingGitRepo(parent: string, host?: string | null) {
  const [found, setFound] = useState<{ key: string; root: string } | null>(null)
  const key = JSON.stringify([parent, host])
  useEffect(() => {
    if (!parent) {
      return
    }
    let stale = false
    const timer = setTimeout(() => {
      const lookup = host
        ? callRuntimeRpc<{ rootPath: string | null }>(
            { kind: 'environment', environmentId: host },
            'repo.enclosingGitRepo',
            { parentPath: parent },
            { timeoutMs: 15000 }
          ).then((r) => r.rootPath)
        : window.api.repos.enclosingGitRepo?.(parent)
      void lookup
        ?.then((root) => {
          if (!stale) {
            setFound(root ? { key, root } : null)
          }
        })
        .catch(() => undefined)
    }, 300)
    return () => {
      stale = true
      clearTimeout(timer)
      setFound(null)
    }
  }, [key, host, parent])
  return found?.key === key ? found.root : null
}
