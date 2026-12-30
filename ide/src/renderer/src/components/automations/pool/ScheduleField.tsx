import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import { getUiWeekdayNames } from '@/i18n/weekday-names'
import type { PoolSchedule } from '../../../../../shared/roan/automations'
import { scheduleFor } from './pool-model'
import { scheduleLabels } from './pool-copy'

const minutes = Array.from({ length: 60 }, (_, i) => String(i).padStart(2, '0'))

export function Choice<T extends string>({
  label,
  value,
  options,
  change
}: {
  label: string
  value: T
  options: Record<T, string>
  change: (value: T) => void
}) {
  return (
    <Select
      value={value}
      onValueChange={(next) => {
        for (const key in options) {
          if (key === next) {
            change(key)
          }
        }
      }}
    >
      <SelectTrigger className="w-full min-w-0" aria-label={label}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent position="popper">
        {Object.entries<string>(options).map(([key, text]) => (
          <SelectItem key={key} value={key}>
            {text}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}

export function ScheduleField({
  rule,
  change
}: {
  rule: PoolSchedule
  change: (rule: PoolSchedule) => void
}) {
  const t = useTranslate()
  const days = getUiWeekdayNames(useIntlLocale())
  const label = t('poolAutomation.schedule', 'Schedule (UTC)')
  return (
    <div className="grid min-w-0 gap-1.5 text-xs font-medium">
      <span>{label}</span>
      <div className="flex flex-wrap items-center gap-2">
        <div className="min-w-28 flex-1">
          <Choice
            label={label}
            value={rule.type}
            options={scheduleLabels(t)}
            change={(type) => change(scheduleFor(type, rule))}
          />
        </div>
        {rule.type === 'weekly' && (
          <div className="min-w-28 flex-1">
            <Choice
              label={t('poolAutomation.weekday', 'Day of week (UTC)')}
              value={String(rule.weekday)}
              options={Object.fromEntries([1, 2, 3, 4, 5, 6, 7].map((day) => [day, days[day % 7]]))}
              change={(day) => change({ ...rule, weekday: Number(day) })}
            />
          </div>
        )}
        {'time' in rule && (
          <Input
            className="w-auto flex-1"
            aria-label={t('poolAutomation.time', 'Time (UTC)')}
            required
            type="time"
            value={rule.time}
            onChange={(event) => change({ ...rule, time: event.currentTarget.value })}
          />
        )}
        {rule.type === 'once' && (
          <Input
            className="w-auto grow"
            aria-label={t('poolAutomation.date', 'Date and time (UTC)')}
            required
            type="datetime-local"
            step="any"
            value={rule.at.replace(/Z$/, '').slice(0, 23)}
            onChange={(event) =>
              change({
                type: 'once',
                at: event.currentTarget.value ? `${event.currentTarget.value}Z` : ''
              })
            }
          />
        )}
        {rule.type === 'hourly' && (
          <div className="min-w-32 flex-1">
            <Choice
              label={t('poolAutomation.minute', 'Minute (UTC)')}
              value={String(rule.minute)}
              options={Object.fromEntries(
                minutes.map((m, i) => [
                  i,
                  t('poolAutomation.atMinute', 'At minute {{minute}}', { minute: m })
                ])
              )}
              change={(minute) => change({ type: 'hourly', minute: Number(minute) })}
            />
          </div>
        )}
        {rule.type === 'cron' && (
          <Input
            className="min-w-40 flex-1"
            aria-label="cron (UTC)"
            required
            maxLength={256}
            variant="code"
            placeholder="0 9 * * MON-FRI"
            value={rule.expr}
            onChange={(event) => change({ type: 'cron', expr: event.currentTarget.value })}
          />
        )}
      </div>
      {rule.type === 'cron' && (
        <span className="font-normal text-muted-foreground">
          {t(
            'poolAutomation.cronHint',
            'Minute, hour, day, month, weekday. Leave at least an hour between runs.'
          )}
        </span>
      )}
    </div>
  )
}
