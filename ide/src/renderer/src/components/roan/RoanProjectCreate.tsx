import React, { useState } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { translate } from '@/i18n/i18n'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { cn } from '@/lib/class-names'
import type { RoanProjectAdapter } from '../../../../shared/roan/types'
import {
  ROAN_PROJECT_NAME_MAX,
  createRoanProject,
  createRoanProjectWithRepository,
  roanProjectNameLength,
  type RoanCreateProjectResult
} from './roan-project-state'

const ADAPTER_OPTIONS: { value: RoanProjectAdapter; label: string }[] = [
  {
    value: '',
    get label() {
      return translate('roan.auto', 'Auto')
    }
  },
  {
    value: 'claude_code',
    get label() {
      return translate('roan.claudeOnly', 'Claude only')
    }
  },
  {
    value: 'codex',
    get label() {
      return translate('roan.gptOnly', 'GPT only')
    }
  }
]

/**
 * 就地新建项目。withAdapter（新建任务对话框）时多出执行器三选一（默认自动，与网页首次引导一致），
 * 并在建成后把 repo 关联到新项目；结果经 onCreated 回传（含关联仓库失败的提示）。
 */
export function RoanProjectCreate({
  empty = false,
  className,
  withAdapter = false,
  askRepository = false,
  repo,
  onCreated,
  onCancel
}: {
  empty?: boolean
  className?: string
  withAdapter?: boolean
  /** Shows an optional repository field and links it once the project exists. */
  askRepository?: boolean
  repo?: string
  onCreated?: (result: RoanCreateProjectResult) => void
  onCancel?: () => void
}): React.JSX.Element {
  const t = useTranslate()

  const [name, setName] = useState(empty ? t('roan.myProjects', 'My projects') : '')
  const [adapter, setAdapter] = useState<RoanProjectAdapter>('')
  const [repository, setRepository] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const tooLong = withAdapter && roanProjectNameLength(name) > ROAN_PROJECT_NAME_MAX

  const create = async (): Promise<void> => {
    if (busy) {
      return
    }
    setBusy(true)
    setError(null)
    try {
      const res = withAdapter
        ? await createRoanProject(name, { defaultAdapter: adapter, repo })
        : askRepository
          ? await createRoanProjectWithRepository(name, repository)
          : await createRoanProject(name)
      if (!res.ok) {
        setError(res.errorMsg || t('roan.couldntCreateProject', 'Couldn’t create project'))
      } else {
        onCreated?.(res)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
    setBusy(false)
  }

  const buttonSize = withAdapter || askRepository ? 'sm' : 'xs'

  const actions = (
    <>
      {onCancel ? (
        <Button
          type="button"
          size={buttonSize}
          variant={askRepository ? 'outline' : 'ghost'}
          className={askRepository ? 'min-w-20' : undefined}
          disabled={busy}
          onClick={onCancel}
          data-testid="roan-project-create-cancel"
        >
          {t('roan.cancel', 'Cancel')}
        </Button>
      ) : null}
      <Button
        type="button"
        size={buttonSize}
        variant={withAdapter || askRepository ? 'default' : 'outline'}
        className={askRepository ? 'min-w-20' : undefined}
        disabled={busy || !name.trim() || tooLong}
        onClick={() => void create()}
        data-testid="roan-project-create"
      >
        {busy
          ? t('roan.creating', 'Creating…')
          : withAdapter
            ? t('roan.confirm', 'Confirm')
            : t('roan.newProject377', 'New project')}
      </Button>
    </>
  )
  return (
    <div
      className={cn(askRepository ? 'space-y-4' : 'space-y-1', className)}
      data-testid="roan-project-create-form"
    >
      <div className="flex flex-wrap items-center gap-2">
        {empty ? (
          <span className="shrink-0 text-xs text-muted-foreground" data-testid="roan-project-empty">
            {t('roan.noProjectsYet', 'No projects yet')}
          </span>
        ) : null}
        <Input
          autoFocus={!empty}
          value={name}
          onChange={(e) => {
            setName(e.target.value)
            setError(null)
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing) {
              return
            }
            if (e.key === 'Enter') {
              e.preventDefault()
              void create()
            } else if (e.key === 'Escape' && (onCancel || withAdapter)) {
              // 只收起输入，不让 Esc 冒泡关掉整个对话框。
              e.preventDefault()
              e.stopPropagation()
              onCancel?.()
            }
          }}
          placeholder={
            withAdapter
              ? t(
                  'roan.projectNameRequiredUpToCharacters',
                  'Project name (required, up to {{value0}} characters)',
                  { value0: ROAN_PROJECT_NAME_MAX }
                )
              : t('roan.projectName', 'Project name')
          }
          aria-label={t('roan.newProjectName', 'New project name')}
          aria-invalid={tooLong || undefined}
          data-testid="roan-project-new-name"
          className="h-8 min-w-0 flex-1 basis-40"
          disabled={busy}
        />
        {!askRepository && actions}
      </div>
      {askRepository ? (
        <label className="flex flex-col gap-2 text-xs">
          <span className="text-muted-foreground">
            {t('roan.codeRepositoryOptional', 'Code repository (optional)')}
          </span>
          <Input
            value={repository}
            onChange={(e) => setRepository(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
                e.preventDefault()
                if (name.trim()) {
                  void create()
                }
              }
            }}
            placeholder={t('roan.repositoryAddressExample', 'owner/name or clone address')}
            data-testid="roan-project-new-repository"
            className="h-8"
            disabled={busy}
          />
        </label>
      ) : null}
      {withAdapter ? (
        <div className="flex flex-wrap items-center gap-2">
          <span className="shrink-0 text-xs text-muted-foreground" id="roan-project-adapter-label">
            {t('roan.executor', 'Executor')}
          </span>
          <div
            className="inline-flex min-w-0 flex-wrap gap-1"
            role="group"
            aria-labelledby="roan-project-adapter-label"
            data-testid="roan-project-adapter"
          >
            {ADAPTER_OPTIONS.map((option) => (
              <Button
                key={option.value || 'auto'}
                type="button"
                size="sm"
                variant={adapter === option.value ? 'secondary' : 'ghost'}
                aria-pressed={adapter === option.value}
                disabled={busy}
                onClick={() => setAdapter(option.value)}
                data-testid={`roan-project-adapter-${option.value || 'auto'}`}
              >
                {option.label}
              </Button>
            ))}
          </div>
        </div>
      ) : null}
      {error || tooLong ? (
        <div
          className="text-xs break-words text-destructive"
          data-testid="roan-project-create-error"
        >
          {error ||
            t(
              'roan.useUpToCharactersForTheProjectName',
              'Use up to {{value0}} characters for the project name',
              { value0: ROAN_PROJECT_NAME_MAX }
            )}
        </div>
      ) : null}
      {askRepository && <div className="flex flex-wrap justify-end gap-2">{actions}</div>}
    </div>
  )
}
