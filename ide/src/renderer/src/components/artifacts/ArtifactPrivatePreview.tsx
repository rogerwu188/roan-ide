import { useState, useEffect } from 'react'
import { Loader2 } from 'lucide-react'
import type {
  ArtifactCloudOperation,
  ArtifactDetails
} from '../../../../shared/artifacts/artifacts'
import { runSharingAction } from '../roan/sharing-auth'
import { callRuntimeRpc } from '@/runtime/rpc/calls/runtime-rpc-call'
import { useTranslate } from '@/i18n/use-translate'

async function privatePreview(id: string): Promise<string | null> {
  const result = await runSharingAction(() =>
    callRuntimeRpc<ArtifactCloudOperation<ArtifactDetails>>({ kind: 'local' }, 'artifacts.read', {
      id
    })
  )
  if (result.status !== 'ok') {
    return null
  }
  const { content, artifact } = result.value
  const html =
    artifact.sourceContentType === 'text/markdown'
      ? await (await import('marked')).marked.parse(content)
      : content
  const { default: purifier } = await import('dompurify')
  const body = purifier.sanitize(html, {
    WHOLE_DOCUMENT: true,
    FORBID_TAGS: ['meta', 'base', 'form', 'iframe', 'object', 'embed', 'link'],
    FORBID_ATTR: ['href', 'xlink:href', 'action', 'srcset', 'target']
  })
  return `<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><style>body{font:16px/1.55 system-ui;padding:1.5rem;overflow-wrap:anywhere}img{max-width:100%}</style>${body}`
}

export function ArtifactPrivatePreview({ id }: { id: string }): React.JSX.Element {
  const t = useTranslate()
  const [html, setHtml] = useState<string | null>()
  useEffect(() => {
    let current = true
    void privatePreview(id)
      .catch(() => null)
      .then((value) => {
        if (current) {
          setHtml(value)
        }
      })
    return () => {
      current = false
    }
  }, [id])
  if (html === undefined) {
    return <Loader2 className="m-auto size-5 animate-spin" />
  }
  if (!html) {
    return (
      <p role="alert" className="m-auto text-sm text-muted-foreground">
        {t('roan.artifactPreviewFailed', 'Could not load the preview.')}
      </p>
    )
  }
  return (
    <iframe
      className="min-h-0 flex-1 border-0 bg-white"
      title={t('auto.components.artifacts.preview', 'Artifact preview')}
      sandbox=""
      referrerPolicy="no-referrer"
      srcDoc={html}
    />
  )
}
