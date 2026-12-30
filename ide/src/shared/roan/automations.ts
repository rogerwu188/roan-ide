export type PoolSchedule =
  | { type: 'once'; at: string }
  | { type: 'hourly'; minute: number }
  | { type: 'daily' | 'weekdays'; time: string }
  | { type: 'weekly'; weekday: number; time: string }
  | { type: 'cron'; expr: string }

export type PoolDefinition = {
  name: string
  project: string
  prompt: string
  task_type: 'coding' | 'other' | 'design' | 'video' | null
  repo: string | null
  base_ref: string | null
  schedule: PoolSchedule
}

export type PoolAutomation = PoolDefinition & {
  id: string
  enabled: boolean
  owner_id: string
  owner_name: string
  can_edit: boolean
  next_run_at: string | null
  pause_reason: string | null
  pause_reason_text: string | null
  created_at: string
  updated_at: string
}

export type PoolRun = {
  automation_id: string
  project: string
  trigger: 'scheduled' | 'manual'
  scheduled_at: string
  triggered_at: string
  task_id: string | null
  status: 'submitted' | 'skipped' | 'failed'
  reason: string | null
  reason_text: string | null
  task_status: string | null
  task_error_code: string | null
}

export type AutomationRequest =
  | { action: 'list'; project?: string }
  | { action: 'get'; id: string }
  | { action: 'runs'; id: string; offset: number; limit: number }
  | { action: 'create'; body: PoolDefinition; expectedOwner?: string }
  | { action: 'update'; id: string; body: Partial<PoolDefinition>; expectedOwner?: string }
  | { action: 'run'; id: string; expectedOwner?: string }
  | { action: 'pause' | 'resume' | 'delete'; id: string; expectedOwner?: string }

export type AutomationData<A extends AutomationRequest['action']> = A extends 'list'
  ? { automations: PoolAutomation[]; max_enabled_per_user: number }
  : A extends 'runs'
    ? { runs: PoolRun[]; has_more: boolean }
    : A extends 'run'
      ? PoolRun
      : A extends 'delete'
        ? { deleted: string }
        : PoolAutomation

export type AutomationResponse<T> = {
  ok: boolean
  status: number
  data?: T
  errorCode?: string
  errorMsg?: string
}

export type AutomationApi = <R extends AutomationRequest>(
  request: R
) => Promise<AutomationResponse<AutomationData<R['action']>>>
