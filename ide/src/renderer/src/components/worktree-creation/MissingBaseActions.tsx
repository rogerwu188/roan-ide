import React from 'react'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'
import type { MissingBaseKind } from '@/lib/workspace/creation/workspace-create-error-format'

/** Ways out of a creation that found no branch to start from. */
export function MissingBaseActions({
  kind,
  onPickBranch,
  onPickProject
}: {
  kind: MissingBaseKind
  onPickBranch?: () => void
  onPickProject?: () => void
}): React.JSX.Element {
  const t = useTranslate()
  return (
    <>
      {onPickBranch && kind === 'missing-base' ? (
        <Button type="button" variant="outline" size="xs" onClick={onPickBranch}>
          {t('components.missingBase.pickBranch', 'Choose a branch')}
        </Button>
      ) : null}
      {onPickProject ? (
        <Button type="button" variant="outline" size="xs" onClick={onPickProject}>
          {t('components.missingBase.pickProject', 'Use another project')}
        </Button>
      ) : null}
    </>
  )
}
