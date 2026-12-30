import React, { useState } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { repositoryName, workspaceRepository, type PoolWorkspace } from './pool-workspace'
import { clearRepositoryError, linkRoanRepository, useRoanProjects } from './roan-project-state'

/** Only the repositories linked to the project can be picked. */
export function LinkedRepositorySelect({
  id,
  repos,
  repo,
  disabled,
  className = 'min-w-0 flex-1 truncate rounded-md border bg-background px-2 py-1',
  onChange
}: {
  id?: string
  repos: string[]
  repo: string
  disabled?: boolean
  className?: string
  onChange: (repo: string) => void
}): React.JSX.Element {
  const t = useTranslate()
  return (
    <select
      id={id}
      className={className}
      aria-label={t('roan.repository', 'Repository')}
      value={repo}
      disabled={disabled || (repos.length === 1 && !!repo)}
      onChange={(event) => onChange(event.target.value)}
    >
      {!repo && (
        <option value="" disabled>
          {t('roan.selectRepository', 'Select a repository')}
        </option>
      )}
      {repos.map((value) => (
        <option key={value} value={value}>
          {value}
        </option>
      ))}
    </select>
  )
}

/** Shown while a project has no linked repository. Nothing is linked or filled in on its own. */
export function ProjectRepositorySetup({
  project,
  workspace,
  disabled,
  canSend,
  onSend
}: {
  project: string
  workspace?: PoolWorkspace | null
  disabled?: boolean
  canSend: boolean
  onSend: () => void
}): React.JSX.Element {
  const t = useTranslate()
  const [address, setAddress] = useState('')
  const [linking, setLinking] = useState(false)
  const [error, setError] = useState('')
  const projects = useRoanProjects()
  const failure = error || (projects.current === project && projects.repositoryError)
  const local = workspaceRepository(workspace)
  const off = disabled || linking

  async function link(repo: string): Promise<void> {
    if (off || !repo.trim()) {
      return
    }
    clearRepositoryError()
    setLinking(true)
    setError('')
    setError((await linkRoanRepository(project, repo)) ?? '')
    setLinking(false)
  }

  return (
    <div className="space-y-2 px-1 pt-2 text-xs" data-testid="roan-project-no-repository">
      <p>
        {t('roan.projectHasNoRepository', 'This project isn’t linked to a code repository yet.')}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          density="compact"
          className="min-w-0 flex-1 basis-40"
          aria-label={t('roan.repositoryAddress', 'Repository address')}
          placeholder={t('roan.repositoryAddressExample', 'owner/name or clone address')}
          value={address}
          disabled={off}
          onChange={(event) => {
            clearRepositoryError()
            setAddress(event.target.value)
            setError('')
          }}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
              event.preventDefault()
              void link(address)
            }
          }}
        />
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={off || !address.trim()}
          onClick={() => void link(address)}
        >
          {linking
            ? t('roan.linkingRepository', 'Linking…')
            : t('roan.linkRepository', 'Link repository')}
        </Button>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {local && (
          <Button
            type="button"
            size="xs"
            variant="outline"
            className="h-auto min-h-6 max-w-full whitespace-normal wrap-anywhere"
            disabled={off}
            onClick={() => void link(local)}
          >
            {t('roan.linkWorkspaceRepository', 'Link this workspace’s repository: {{repo}}', {
              repo: repositoryName(local)
            })}
          </Button>
        )}
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={off || !canSend}
          onClick={() => {
            clearRepositoryError()
            onSend()
          }}
        >
          {t('roan.sendWithoutRepository', 'Send without a repository')}
        </Button>
      </div>
      {failure && (
        <p role="alert" className="text-destructive [overflow-wrap:anywhere]">
          {failure}
        </p>
      )}
    </div>
  )
}
