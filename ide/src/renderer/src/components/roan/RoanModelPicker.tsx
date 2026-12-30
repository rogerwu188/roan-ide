import { useTranslate } from '@/i18n/use-translate'
import React from 'react'
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue
} from '@/components/ui/select'
import {
  taskModelText,
  type RoanModelGroup,
  type RoanModelOption
} from '../../../../shared/roan/task-model'

const AUTO_MODEL = '__auto_model__'

/** 新建任务的「模型」下拉；选中可调强度的模型（GPT / Codex）时多出「强度」下拉。 */
export function RoanModelPicker({
  groups,
  model,
  effort,
  option,
  disabled,
  portalContainer,
  onModelChange,
  onEffortChange
}: {
  groups: RoanModelGroup[]
  /** '' 表示「自动（按机器默认）」。 */
  model: string
  effort?: string
  option?: RoanModelOption
  disabled?: boolean
  portalContainer?: HTMLElement | null
  onModelChange: (value: string) => void
  onEffortChange: (value: string) => void
}): React.JSX.Element {
  const t = useTranslate()
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2" data-testid="roan-task-model-row">
      <div className="min-w-0 space-y-1">
        <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-model">
          {taskModelText(t).label}
        </label>
        <Select
          value={model || AUTO_MODEL}
          onValueChange={(next) => onModelChange(next === AUTO_MODEL ? '' : next)}
          disabled={disabled}
        >
          <SelectTrigger
            id="roan-task-model"
            size="sm"
            data-testid="roan-task-model"
            className="w-full min-w-0"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent position="popper" portalContainer={portalContainer}>
            <SelectItem value={AUTO_MODEL}>{taskModelText(t).auto}</SelectItem>
            {groups.map((group) => (
              <SelectGroup key={group.adapter}>
                <SelectLabel>{group.label}</SelectLabel>
                {group.options.map((item) => (
                  <SelectItem
                    key={item.value}
                    value={item.value}
                    title={item.value}
                    data-testid={`roan-task-model-option-${item.value}`}
                    description={item.available ? undefined : taskModelText(t).queued}
                  >
                    {item.label}
                  </SelectItem>
                ))}
              </SelectGroup>
            ))}
          </SelectContent>
        </Select>
      </div>
      {option?.efforts.length ? (
        <div className="min-w-0 space-y-1">
          <label className="text-xs font-medium text-muted-foreground" htmlFor="roan-task-effort">
            {taskModelText(t).effort}
          </label>
          <Select
            value={effort ?? option.defaultEffort ?? ''}
            onValueChange={onEffortChange}
            disabled={disabled}
          >
            <SelectTrigger
              id="roan-task-effort"
              size="sm"
              data-testid="roan-task-effort"
              className="w-full min-w-0"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent position="popper" portalContainer={portalContainer}>
              {option.efforts.map((value) => (
                <SelectItem key={value} value={value}>
                  {value}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      ) : null}
    </div>
  )
}
