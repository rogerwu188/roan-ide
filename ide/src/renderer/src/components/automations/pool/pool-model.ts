import type {
  PoolAutomation,
  PoolDefinition,
  PoolSchedule
} from '../../../../../shared/roan/automations'
import type { AutomationTemplate } from '../authoring/automation-templates'

export function newDefinition(project: string, template?: AutomationTemplate): PoolDefinition {
  const time = template?.time ?? '09:00'
  const schedule: PoolSchedule =
    template?.preset === 'hourly'
      ? { type: 'hourly', minute: Number(time.slice(3)) }
      : template?.preset === 'weekly'
        ? { type: 'weekly', weekday: Number(template.dayOfWeek ?? 1) || 7, time }
        : { type: template?.preset === 'weekdays' ? 'weekdays' : 'daily', time }
  return {
    name: template?.name ?? '',
    prompt: template?.prompt ?? '',
    project,
    task_type: template ? 'coding' : null,
    repo: null,
    base_ref: null,
    schedule
  }
}

export function scheduleFor(type: PoolSchedule['type'], previous: PoolSchedule): PoolSchedule {
  const time = 'time' in previous ? previous.time : '09:00'
  switch (type) {
    case 'once':
      return { type, at: '' }
    case 'hourly':
      return { type, minute: Number(time.slice(3)) }
    case 'weekly':
      return { type, time, weekday: 1 }
    case 'weekdays':
    case 'daily':
      return { type, time }
    case 'cron':
      return { type, expr: '' }
  }
}

export function definitionChanges(
  original: PoolAutomation,
  next: PoolDefinition
): Partial<PoolDefinition> {
  const changes: Partial<PoolDefinition> = {}
  for (const field of ['name', 'prompt', 'project', 'task_type', 'repo', 'base_ref'] as const) {
    if (original[field] !== next[field]) {
      Object.assign(changes, { [field]: next[field] })
    }
  }
  if (JSON.stringify(original.schedule) !== JSON.stringify(next.schedule)) {
    changes.schedule = next.schedule
  }
  return changes
}
