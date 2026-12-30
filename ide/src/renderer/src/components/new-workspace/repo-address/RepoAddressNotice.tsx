import React from 'react'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'

/** Shown under the task field while it holds only a repository address. */
export function RepoAddressNotice({
  matchingRepoName,
  onSwitch,
  onClone,
  onUseAsTask
}: {
  /** Set when the repository is already in the project list. */
  matchingRepoName: string | null
  onSwitch: () => void
  onClone: () => void
  onUseAsTask: () => void
}): React.JSX.Element {
  const t = useTranslate()
  return (
    <div
      role="status"
      className="space-y-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-xs"
    >
      <p>
        {matchingRepoName !== null
          ? t(
              'components.repoAddressNotice.alreadyAdded',
              'This is a repository address. It is already in your projects.'
            )
          : t(
              'components.repoAddressNotice.offerClone',
              'This is a repository address. Clone it to this computer and add it as a project?'
            )}
      </p>
      <div className="flex flex-wrap items-center gap-1.5">
        {matchingRepoName !== null ? (
          <Button type="button" variant="outline" size="xs" onClick={onSwitch}>
            {t(
              'auto.components.new.workspace.SmartWorkspaceNameField.switchToRepo',
              'Switch to {{name}}',
              { name: matchingRepoName }
            )}
          </Button>
        ) : (
          <Button type="button" variant="outline" size="xs" onClick={onClone}>
            {t('components.repoAddressNotice.cloneAndAdd', 'Clone and add')}
          </Button>
        )}
        <Button type="button" variant="ghost" size="xs" onClick={onUseAsTask}>
          {t('components.repoAddressNotice.useAsTask', 'Use it as the task')}
        </Button>
      </div>
    </div>
  )
}
