import { useTranslate } from '@/i18n/use-translate'
import React, { useState } from 'react'
import { RoanProjectCreate } from './RoanProjectCreate'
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
  placeholder,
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
  const t = useTranslate()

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
        <SelectValue placeholder={placeholder ?? t('roan.selectAProject', 'Select a project')} />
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
            {t('roan.newProject', '＋ New project')}
          </SelectItem>
        ) : null}
      </SelectContent>
    </Select>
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
  const t = useTranslate()

  const { loaded, loading, projects, error, current } = useRoanProjects()
  const [creating, setCreating] = useState(false)
  const changeCreating = (next: boolean): void => {
    setCreating(next)
    onCreatingChange?.(next)
  }
  const label = showLabel ? (
    <label className="text-xs font-medium" htmlFor={id}>
      {t('roan.project', 'Project')}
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
        <div className="text-xs text-muted-foreground">
          {t('roan.loadingProjects', 'Loading projects…')}
        </div>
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
        emptyOptionLabel={allowAll ? t('roan.allProjects', 'All projects') : undefined}
        placeholder={t('roan.selectAProject', 'Select a project')}
        disabled={loading || disabled}
        testId={testId}
        ariaLabel={t('roan.project', 'Project')}
        portalContainer={portalContainer}
      />
    </div>
  )
}
