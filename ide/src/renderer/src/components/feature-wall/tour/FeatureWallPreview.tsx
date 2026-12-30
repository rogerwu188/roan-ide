import { useTranslate } from '@/i18n/use-translate'
import { useState } from 'react'
import type { JSX } from 'react'
import {
  getFeatureWallMediaTile,
  type FeatureWallWorkflow
} from '../../../../../shared/feature-education/explore/feature-wall-workflows'
import type { FeatureWallOpenSourceTelemetry } from '../../../../../shared/telemetry/schemas/telemetry-property-schemas'
import { track } from '@/diagnostics/telemetry/telemetry'
import { getLocalizedFeatureWallTileTitle } from './feature-wall-tour-localized-copy'

export function PreviewMedia(props: {
  posterUrl: string | null
  gifUrl: string | null
  showGif: boolean
  workflowTitle: string
}): JSX.Element {
  const { posterUrl, gifUrl, showGif, workflowTitle } = props
  const [posterFailed, setPosterFailed] = useState(false)
  const [gifFailed, setGifFailed] = useState(false)
  const renderPoster = posterUrl !== null && !posterFailed
  const renderGif = showGif && gifUrl !== null && !gifFailed

  return (
    <figure
      className="relative aspect-[16/10] w-full overflow-hidden rounded-md border border-border bg-muted"
      aria-hidden
    >
      {renderPoster ? (
        <img
          src={posterUrl ?? undefined}
          alt=""
          className="absolute inset-0 size-full object-cover"
          draggable={false}
          onError={() => setPosterFailed(true)}
        />
      ) : null}
      {renderGif ? (
        <img
          src={gifUrl ?? undefined}
          alt=""
          className="absolute inset-0 size-full object-cover"
          draggable={false}
          onError={() => setGifFailed(true)}
        />
      ) : null}
      {!renderPoster && !renderGif ? (
        <div className="absolute inset-0 flex items-end p-4">
          <span className="text-sm font-semibold text-foreground">{workflowTitle}</span>
        </div>
      ) : null}
    </figure>
  )
}

export function WorkflowHelp(props: {
  workflow: FeatureWallWorkflow
  source: FeatureWallOpenSourceTelemetry
}): JSX.Element {
  const t = useTranslate()

  const { workflow, source } = props
  const items = [workflow.primaryTileId, ...workflow.relatedTileIds]
    .map((id) => getFeatureWallMediaTile(id))
    .filter((tile): tile is NonNullable<typeof tile> => tile !== null)
  return (
    <details className="mx-auto w-full min-w-0 max-w-xl rounded-md border border-border bg-muted/30 text-xs">
      <summary className="cursor-pointer px-3 py-2 font-medium text-foreground">
        {t('roan.instructions', 'Instructions')}
      </summary>
      <p className="px-3 pb-2 leading-relaxed text-muted-foreground">{workflow.helpText(t)}</p>
      {items.map((tile) => (
        <details
          key={tile.id}
          className="border-t border-border px-3"
          onToggle={(event) => {
            if (event.currentTarget.open) {
              track('feature_wall_docs_clicked', {
                group_id: workflow.id,
                tile_id: tile.id,
                source
              })
              track('feature_wall_tile_clicked', { tile_id: tile.id })
            }
          }}
        >
          <summary className="cursor-pointer py-2 break-words text-foreground">
            {getLocalizedFeatureWallTileTitle(tile.id)}
          </summary>
          <p className="pb-2 leading-relaxed text-muted-foreground">{tile.helpText(t)}</p>
        </details>
      ))}
    </details>
  )
}
