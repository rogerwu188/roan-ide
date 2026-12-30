import { useState } from 'react'
import { ChevronRight, Cloud } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { DialogCancel } from '@/components/ui/dialog-parts'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { RoanProjectSelect } from '@/components/roan/RoanProjectSelect'
import {
  projectOptionValue,
  refreshRoanProjects,
  useRoanProjects
} from '@/components/roan/roan-project-state'
import { useTranslate } from '@/i18n/use-translate'
import { Choice, ScheduleField } from './ScheduleField'
import type { PoolAutomation, PoolDefinition } from '../../../../../shared/roan/automations'
import type { AutomationTemplate } from '../authoring/automation-templates'
import { newDefinition } from './pool-model'

const fieldClass = 'grid min-w-0 content-start gap-1.5 text-xs font-medium'
export function PoolEditor({
  original,
  template,
  error,
  busy,
  close,
  save
}: {
  original?: PoolAutomation
  template?: AutomationTemplate
  error: string
  busy: boolean
  close: () => void
  save: (definition: PoolDefinition) => void
}) {
  const t = useTranslate()
  const { current, projects, error: projectError, loading } = useRoanProjects()
  const [draft, setDraft] = useState<PoolDefinition>(
    () => original ?? newDefinition(current, template)
  )
  const [invalid, setInvalid] = useState('')
  const update = (patch: Partial<PoolDefinition>) => {
    setDraft((prev) => ({ ...prev, ...patch }))
    setInvalid('')
  }
  const project = projects.find((p) => projectOptionValue(p) === draft.project)
  const defaultHint = t('poolAutomation.default', 'Project default')
  const taskTypes = {
    auto: t('roan.auto', 'Auto'),
    coding: t('poolAutomation.coding', 'Coding'),
    design: t('poolAutomation.design', 'Design'),
    video: t('poolAutomation.video', 'Video'),
    other: t('poolAutomation.other', 'Other')
  }
  const category = t('poolAutomation.category', 'Task category')
  const submit = () => {
    const rule = draft.schedule
    if (
      rule !== original?.schedule &&
      rule.type === 'once' &&
      !(Date.parse(rule.at) > Date.now())
    ) {
      setInvalid(t('poolAutomation.future', 'Choose a future date and time in UTC.'))
      return
    }
    if (rule.type === 'cron' && rule.expr.trim().split(/\s+/).length !== 5) {
      setInvalid(
        t(
          'poolAutomation.badTime',
          'Choose a valid UTC schedule with at least an hour between runs.'
        )
      )
      return
    }
    save({
      ...draft,
      name: draft.name.trim(),
      repo: draft.repo?.trim() || null,
      base_ref: draft.base_ref?.trim() || null
    })
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) {
          close()
        }
      }}
    >
      <DialogContent size="form" scrollable busy={busy}>
        <DialogHeader>
          <DialogTitle>
            {original
              ? t('poolAutomation.editTitle', 'Edit automation')
              : t('poolAutomation.create', 'New automation')}
          </DialogTitle>
          <DialogDescription className="flex items-center gap-1.5 pt-1">
            <Cloud className="size-4" />
            {t('roan.runOn', 'Run on')} · {t('roan.computePool', 'Compute pool')}
          </DialogDescription>
        </DialogHeader>
        <form
          className="grid gap-4"
          onSubmit={(event) => {
            event.preventDefault()
            if (!busy) {
              submit()
            }
          }}
        >
          <fieldset disabled={busy} className="grid min-w-0 gap-4">
            <label className={fieldClass}>
              {t('poolAutomation.name', 'Name')}
              <Input
                required
                maxLength={120}
                value={draft.name}
                onChange={(event) => update({ name: event.currentTarget.value })}
              />
            </label>
            <div className="grid grid-cols-2 gap-3">
              <div className={fieldClass}>
                <label htmlFor="pool-project">{t('roan.project', 'Project')}</label>
                <RoanProjectSelect
                  id="pool-project"
                  className="h-9"
                  projects={projects}
                  value={draft.project}
                  disabled={loading}
                  onChange={(value) => {
                    if (value !== draft.project) {
                      update({ project: value, repo: null, base_ref: null })
                    }
                  }}
                />
              </div>
              <div className={fieldClass}>
                {category}
                <Choice
                  label={category}
                  options={taskTypes}
                  value={draft.task_type ?? 'auto'}
                  change={(value) => update({ task_type: value === 'auto' ? null : value })}
                />
              </div>
            </div>
            {projectError || (!loading && !projects.length) ? (
              <div className="text-xs text-destructive">
                {projectError || t('poolAutomation.noProjects', 'No available projects.')}
                <Button
                  type="button"
                  variant="link"
                  size="sm"
                  onClick={() => void refreshRoanProjects()}
                >
                  {t('roan.retry', 'Retry')}
                </Button>
              </div>
            ) : null}
            <label className={fieldClass}>
              {t('poolAutomation.prompt', 'Task instructions')}
              <Textarea
                required
                rows={5}
                className="min-h-28 resize-y font-normal"
                value={draft.prompt}
                onChange={(event) => update({ prompt: event.currentTarget.value })}
              />
            </label>
            <ScheduleField rule={draft.schedule} change={(schedule) => update({ schedule })} />
            <details
              className="group border-t border-border pt-3"
              open={!!(original?.repo || original?.base_ref)}
            >
              <summary className="flex cursor-pointer list-none items-center gap-2 text-xs font-medium">
                <ChevronRight className="size-4 group-open:rotate-90" />
                {t('poolAutomation.repository', 'Repository and branch')}
                <span className="ml-auto truncate font-normal text-muted-foreground">
                  {[draft.repo, draft.base_ref].filter(Boolean).join(' · ') || defaultHint}
                </span>
              </summary>
              <div className="mt-3 grid grid-cols-2 gap-3">
                <label className={fieldClass}>
                  {t('roan.repository', 'Repository')}
                  <Input
                    list="pool-repos"
                    maxLength={2048}
                    placeholder={project?.default_repo || defaultHint}
                    value={draft.repo ?? ''}
                    onChange={(event) => update({ repo: event.currentTarget.value })}
                  />
                  <datalist id="pool-repos">
                    {project?.repos?.map((repo) => (
                      <option key={repo} value={repo} />
                    ))}
                  </datalist>
                </label>
                <label className={fieldClass}>
                  {t('poolAutomation.branch', 'Base branch')}
                  <Input
                    maxLength={512}
                    placeholder={project?.default_base_ref || defaultHint}
                    value={draft.base_ref ?? ''}
                    onChange={(event) => update({ base_ref: event.currentTarget.value })}
                  />
                </label>
              </div>
            </details>
          </fieldset>
          {(invalid || error) && (
            <p role="alert" className="text-sm text-destructive">
              {invalid || error}
            </p>
          )}
          <DialogFooter>
            <DialogCancel />
            <Button
              type="submit"
              disabled={
                busy || !project || !!projectError || !draft.name.trim() || !draft.prompt.trim()
              }
            >
              {original ? t('poolAutomation.save', 'Save') : t('poolAutomation.add', 'Create')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
