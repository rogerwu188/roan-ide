import React, { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import { cn } from '@/lib/class-names'
import type { RoanProjectAdapter, RoanProjectOption } from '../../../../shared/roan/types'
import {
  ROAN_PROJECT_NAME_MAX,
  createRoanProject,
  roanProjectNameLength,
  type RoanCreateProjectResult,
  projectOptionLabel,
  projectOptionValue,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'

const ALL_VALUE = '__all_projects__'
const CREATE_VALUE = '__create_project__'

/** 项目下拉（新建任务弹框与工作台任务列表共用）：display_name 显示，name 提交。 */
export function RoanProjectSelect({
  projects,
  value,
  onChange,
  onCreate,
  emptyOptionLabel,
  placeholder = '请选择项目',
  id,
  disabled,
  className,
  testId,
  ariaLabel,
  portalContainer
}: {
  projects: RoanProjectOption[]
  value: string
  onChange: (value: string) => void
  onCreate?: () => void
  /** 传入后提供空值选项（如「全部项目」）；不传时空值显示占位「请选择项目」。 */
  emptyOptionLabel?: string
  placeholder?: string
  id?: string
  disabled?: boolean
  className?: string
  testId?: string
  ariaLabel?: string
  portalContainer?: HTMLElement | null
}): React.JSX.Element {
  const values = projects.map(projectOptionValue)
  const selected = value && values.includes(value) ? value : ''
  const radixValue = selected || (emptyOptionLabel !== undefined ? ALL_VALUE : '')
  return (
    <Select
      value={radixValue}
      onValueChange={(next) => {
        if (onCreate && next === CREATE_VALUE) {
          onCreate()
        } else {
          onChange(next === ALL_VALUE ? '' : next)
        }
      }}
      disabled={disabled}
    >
      <SelectTrigger
        id={id}
        size="sm"
        aria-label={ariaLabel}
        data-testid={testId}
        className={cn('w-full min-w-0', className)}
      >
        <SelectValue placeholder={placeholder} />
      </SelectTrigger>
      <SelectContent
        position="popper"
        portalContainer={portalContainer}
        data-testid={testId ? `${testId}-menu` : undefined}
      >
        {emptyOptionLabel !== undefined ? (
          <SelectItem value={ALL_VALUE} data-testid={testId ? `${testId}-option-all` : undefined}>
            {emptyOptionLabel}
          </SelectItem>
        ) : null}
        {projects.map((p) => {
          const optionValue = projectOptionValue(p)
          return (
            <SelectItem
              key={optionValue}
              value={optionValue}
              data-testid={testId ? `${testId}-option-${optionValue}` : undefined}
            >
              {projectOptionLabel(p)}
            </SelectItem>
          )
        })}
        {onCreate ? (
          <SelectItem
            value={CREATE_VALUE}
            className="sticky bottom-0 z-10 rounded-none border-t border-floating-border bg-floating-surface text-primary"
            data-testid="roan-project-new-option"
          >
            ＋ 新建项目
          </SelectItem>
        ) : null}
      </SelectContent>
    </Select>
  )
}

const ADAPTER_OPTIONS: { value: RoanProjectAdapter; label: string }[] = [
  { value: '', label: '自动' },
  { value: 'claude_code', label: '只用 Claude' },
  { value: 'codex', label: '只用 GPT' }
]

/**
 * 就地新建项目。withAdapter（新建任务对话框）时多出执行器三选一（默认自动，与网页首次引导一致），
 * 并在建成后把 repo 关联到新项目；结果经 onCreated 回传（含关联仓库失败的提示）。
 */
export function RoanProjectCreate({
  empty = false,
  className,
  withAdapter = false,
  repo,
  onCreated,
  onCancel
}: {
  empty?: boolean
  className?: string
  withAdapter?: boolean
  repo?: string
  onCreated?: (result: RoanCreateProjectResult) => void
  onCancel?: () => void
}): React.JSX.Element {
  const [name, setName] = useState(empty ? '我的项目' : '')
  const [adapter, setAdapter] = useState<RoanProjectAdapter>('')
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
        : await createRoanProject(name)
      if (!res.ok) {
        setError(res.errorMsg || '新建项目失败')
      } else {
        onCreated?.(res)
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
    setBusy(false)
  }

  const buttonSize = withAdapter ? 'sm' : 'xs'
  const buttonClass = withAdapter ? 'text-xs' : undefined

  return (
    <div className={cn('space-y-1', className)} data-testid="roan-project-create-form">
      <div className="flex flex-wrap items-center gap-2">
        {empty ? (
          <span className="shrink-0 text-xs text-muted-foreground" data-testid="roan-project-empty">
            你还没有项目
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
          placeholder={withAdapter ? `项目名（必填，最多 ${ROAN_PROJECT_NAME_MAX} 字）` : '项目名称'}
          aria-label="新项目名称"
          aria-invalid={tooLong || undefined}
          data-testid="roan-project-new-name"
          className="h-8 min-w-0 flex-1 basis-40 text-xs"
          disabled={busy}
        />
        <Button
          type="button"
          size={buttonSize}
          variant={withAdapter ? 'default' : 'outline'}
          className={buttonClass}
          disabled={busy || !name.trim() || tooLong}
          onClick={() => void create()}
          data-testid="roan-project-create"
        >
          {busy ? '创建中…' : withAdapter ? '确定' : '新建项目'}
        </Button>
        {onCancel ? (
          <Button
            type="button"
            size={buttonSize}
            variant="ghost"
            className={buttonClass}
            disabled={busy}
            onClick={onCancel}
            data-testid="roan-project-create-cancel"
          >
            取消
          </Button>
        ) : null}
      </div>
      {withAdapter ? (
        <div className="flex flex-wrap items-center gap-2">
          <span className="shrink-0 text-xs text-muted-foreground" id="roan-project-adapter-label">
            执行器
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
                className={cn(
                  'text-xs',
                  adapter === option.value && 'ring-1 ring-inset ring-border'
                )}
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
          {error || `项目名最多 ${ROAN_PROJECT_NAME_MAX} 个字`}
        </div>
      ) : null}
    </div>
  )
}

/** 项目选择区：加载中 / 出错 / 无项目（新建） / 下拉。供弹框与工作台共用。 */
export function RoanProjectPicker({
  id,
  allowAll,
  testId,
  className,
  showLabel = true,
  disabled,
  onCreatingChange,
  portalContainer,
  createWithAdapter = false,
  createRepo,
  onProjectCreated
}: {
  id?: string
  allowAll?: boolean
  testId?: string
  className?: string
  showLabel?: boolean
  disabled?: boolean
  onCreatingChange?: (creating: boolean) => void
  portalContainer?: HTMLElement | null
  /** 新建项目时提供执行器三选一，并按 createRepo 关联仓库（新建任务对话框）。 */
  createWithAdapter?: boolean
  createRepo?: string
  onProjectCreated?: (result: RoanCreateProjectResult) => void
}): React.JSX.Element {
  const { loaded, loading, projects, error, current } = useRoanProjects()
  const [creating, setCreating] = useState(false)
  const changeCreating = (next: boolean): void => {
    setCreating(next)
    onCreatingChange?.(next)
  }
  const label = showLabel ? (
    <label className="text-xs font-medium" htmlFor={id}>
      项目
    </label>
  ) : null

  if (creating) {
    return (
      <div className={cn('space-y-2', className)}>
        {label}
        <RoanProjectCreate
          withAdapter={createWithAdapter}
          repo={createRepo}
          onCreated={(result) => {
            changeCreating(false)
            onProjectCreated?.(result)
          }}
          onCancel={() => changeCreating(false)}
        />
      </div>
    )
  }
  if (!loaded && loading) {
    return (
      <div className={cn('space-y-2', className)}>
        {label}
        <div className="text-xs text-muted-foreground">正在读取项目…</div>
      </div>
    )
  }
  if (error && projects.length === 0) {
    return (
      <div className={cn('space-y-2', className)}>
        {label}
        <div className="text-xs text-destructive">{error}</div>
      </div>
    )
  }
  if (loaded && projects.length === 0) {
    return (
      <div className={cn('space-y-2', className)}>
        {label}
        <RoanProjectCreate
          empty
          withAdapter={createWithAdapter}
          repo={createRepo}
          onCreated={onProjectCreated}
        />
      </div>
    )
  }
  return (
    <div className={cn('space-y-2', className)}>
      {label}
      <RoanProjectSelect
        id={id}
        projects={projects}
        value={current}
        onChange={(value) => selectRoanProject(value)}
        onCreate={allowAll ? undefined : () => changeCreating(true)}
        emptyOptionLabel={allowAll ? '全部项目' : undefined}
        placeholder="请选择项目"
        disabled={loading || disabled}
        testId={testId}
        ariaLabel="项目"
        portalContainer={portalContainer}
      />
    </div>
  )
}
