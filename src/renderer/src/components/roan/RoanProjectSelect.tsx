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
import type { RoanProjectOption } from '../../../../shared/roan/types'
import {
  createRoanProject,
  projectOptionLabel,
  projectOptionValue,
  selectRoanProject,
  useRoanProjects
} from './roan-project-state'

const ALL_VALUE = '__all_projects__'

/** 项目下拉（新建任务弹框与工作台任务列表共用）：display_name 显示，name 提交。 */
export function RoanProjectSelect({
  projects,
  value,
  onChange,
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
  const radixValue = selected || (emptyOptionLabel !== undefined ? ALL_VALUE : undefined)
  return (
    <Select
      value={radixValue}
      onValueChange={(next) => onChange(next === ALL_VALUE ? '' : next)}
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
      </SelectContent>
    </Select>
  )
}

const DEFAULT_NEW_PROJECT_NAME = '我的项目'

/** 没有任何项目时：一行「你还没有项目」+ 输入框（默认「我的项目」）+「新建项目」按钮。 */
export function RoanProjectEmptyCreate({
  className,
  onError
}: {
  className?: string
  onError?: (message: string | null) => void
}): React.JSX.Element {
  const [name, setName] = useState(DEFAULT_NEW_PROJECT_NAME)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const create = async (): Promise<void> => {
    if (busy) return
    setBusy(true)
    setError(null)
    onError?.(null)
    try {
      const res = await createRoanProject(name)
      if (!res.ok) {
        const message = res.errorMsg || '新建项目失败'
        setError(message)
        onError?.(message)
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      setError(message)
      onError?.(message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={cn('space-y-1', className)}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="shrink-0 text-xs text-muted-foreground" data-testid="roan-project-empty">
          你还没有项目
        </span>
        <Input
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault()
              void create()
            }
          }}
          placeholder="项目名称"
          aria-label="新项目名称"
          data-testid="roan-project-new-name"
          className="h-8 min-w-0 flex-1 text-xs"
          disabled={busy}
        />
        <Button
          type="button"
          size="xs"
          variant="outline"
          disabled={busy || !name.trim()}
          onClick={() => void create()}
          data-testid="roan-project-create"
        >
          {busy ? '创建中…' : '新建项目'}
        </Button>
      </div>
      {error ? <div className="text-xs text-destructive">{error}</div> : null}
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
  portalContainer
}: {
  id?: string
  allowAll?: boolean
  testId?: string
  className?: string
  showLabel?: boolean
  portalContainer?: HTMLElement | null
}): React.JSX.Element {
  const { loaded, loading, projects, error, current } = useRoanProjects()
  const label = showLabel ? (
    <label className="text-xs font-medium" htmlFor={id}>
      项目
    </label>
  ) : null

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
        <RoanProjectEmptyCreate />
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
        emptyOptionLabel={allowAll ? '全部项目' : undefined}
        placeholder="请选择项目"
        disabled={loading}
        testId={testId}
        ariaLabel="项目"
        portalContainer={portalContainer}
      />
    </div>
  )
}
