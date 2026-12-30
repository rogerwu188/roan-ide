import type {
  AutomationResponse,
  PoolRun,
  PoolSchedule
} from '../../../../../shared/roan/automations'
import { serviceError } from '../../../../../shared/roan/service-copy'
import { statusLabel } from '@/components/roan/task-labels'
import { getUiWeekdayNames } from '@/i18n/weekday-names'
import type { Translate } from '@/i18n/use-translate'

export function scheduleLabels(t: Translate): Record<PoolSchedule['type'], string> {
  return {
    once: t('poolAutomation.once', 'Once'),
    hourly: t('poolAutomation.hourly', 'Hourly'),
    daily: t('poolAutomation.daily', 'Daily'),
    weekdays: t('poolAutomation.weekdays', 'Weekdays'),
    weekly: t('poolAutomation.weekly', 'Weekly'),
    cron: 'cron'
  }
}

export function utcTime(stamp: string | null): string {
  return stamp
    ? stamp
        .replace('T', ' ')
        .replace(/(\d{2}:\d{2}):00(?:\.0+)?Z$/, '$1')
        .replace(/Z$/, '')
    : '—'
}

export function scheduleText(rule: PoolSchedule, t: Translate, locale: string): string {
  switch (rule.type) {
    case 'once':
      return t('poolAutomation.onceAt', 'Once at {{time}}', { time: utcTime(rule.at) })
    case 'hourly':
      return t('poolAutomation.hourlyAt', 'Hourly at minute {{minute}}', {
        minute: String(rule.minute).padStart(2, '0')
      })
    case 'weekly':
      return t(
        'auto.components.automations.automation.schedule.label.cc71e252ba',
        '{{day}}s at {{time}}',
        { day: getUiWeekdayNames(locale)[rule.weekday % 7], time: rule.time }
      )
    case 'daily':
      return t(
        'auto.components.automations.automation.schedule.label.280ccd2701',
        'Daily at {{time}}',
        { time: rule.time }
      )
    case 'weekdays':
      return t(
        'auto.components.automations.automation.schedule.label.3f1422adc1',
        'Weekdays at {{time}}',
        { time: rule.time }
      )
    case 'cron':
      return rule.expr
  }
}

export function reason(code: string | null, fallback: string | null, t: Translate): string {
  switch (code) {
    case 'PROJECT_FORBIDDEN':
      return t('poolAutomation.lostAccess', 'The creator lost access to the project.')
    case 'PROJECT_ARCHIVED':
      return t('poolAutomation.archived', 'The project was archived.')
    case 'MEMBER_REMOVED':
      return t('poolAutomation.removed', 'The creator was removed.')
    case 'KEY_INVALID':
      return t('poolAutomation.invalidKey', 'The access key expired. Sign in again to resume.')
    case 'PREVIOUS_ACTIVE':
      return t('poolAutomation.active', 'The previous task is still active.')
    case 'TOO_OLD':
      return t('poolAutomation.tooOld', 'The scheduled time was over 24 hours ago.')
    case 'SUBMIT_FAILED':
      return t('poolAutomation.submitFailed', 'Submission failed')
    default:
      return serviceError(code, t) || fallback || code || ''
  }
}

export function runLabel(run: PoolRun, t: Translate): string {
  if (run.status === 'skipped') {
    return t('poolAutomation.skipped', 'Skipped')
  }
  if (run.status === 'failed') {
    return t('poolAutomation.submitFailed', 'Submission failed')
  }
  return run.task_status
    ? statusLabel(run.task_status, t)
    : t('poolAutomation.submitted', 'Submitted')
}

export function requestError(response: AutomationResponse<unknown>, t: Translate): string {
  if (response.errorCode === 'AUTOMATION_NOT_FOUND') {
    return t(
      'poolAutomation.missing',
      'This automation is unavailable or you no longer have access.'
    )
  }
  if (response.status === 403) {
    return t(
      'roan.accessDeniedCheckAccountAndProjectPermissions',
      'Access denied. Check account and project permissions.'
    )
  }
  switch (response.errorCode) {
    case 'BAD_AUTOMATION_SCHEDULE':
      return t(
        'poolAutomation.badTime',
        'Choose a valid UTC schedule with at least an hour between runs.'
      )
    case 'AUTOMATION_LIMIT':
      return t('poolAutomation.limit', 'Pause another automation before enabling this one.')
    case 'AUTOMATION_CHANGED':
      return t('poolAutomation.changed', 'This automation changed. Refresh and try again.')
    case 'BAD_AUTOMATION':
      return t('poolAutomation.badFields', 'Check the automation fields and try again.')
    default:
      return (
        serviceError(response.errorCode, t) ||
        response.errorMsg ||
        t('poolAutomation.failed', 'Couldn’t load automations. Try again.')
      )
  }
}
