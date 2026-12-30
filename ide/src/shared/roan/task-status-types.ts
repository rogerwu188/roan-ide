export type RoanTaskOutput = {
  id?: string
  name?: string
  mime?: string
  size?: number
  status?: string
  expires_at?: string
  storage_error?: string
  role?: string
  task_id?: string
  sha256?: string
  url?: string
  download_url?: string
  previous_attempt?: number
}

export type RoanRecoveredResult = {
  worker_id: string
  attempt: number
  leased_at: string
  recovered_at: string
  adopted: boolean
  result: {
    final_text?: string | null
    branch?: string | null
    commit_sha?: string | null
    [key: string]: unknown
  }
  outputs: RoanTaskOutput[]
}

export type RoanOutputsNote = {
  packed: number | unknown[]
  archive: string | null
  archive_uploaded: boolean
  not_uploaded: number | unknown[]
  text: string
}

export type RoanTaskStall = {
  suspected: boolean
  state: string
  reasons: string[]
  reason_text: string
  quiet_s: number
  quiet_threshold_s: number
  achievement_at: string | null
}

export type RoanTaskFinishing = {
  stage: 'push' | 'upload'
  file?: string | null
  n?: number
  of?: number
  done?: number
  size?: number
  pct?: number | null
  since?: string
  at?: string
}

/** Where the merge and release of this task's code stand. The server words it, with _en beside it. */
export type RoanTaskMerge = {
  state?: string
  state_text?: string
  state_text_en?: string
  settled?: boolean
  release_state?: 'checking' | 'published' | 'unconfirmed'
  version?: string | null
  [key: string]: unknown
}

export type RoanTaskStatusFields = {
  merge?: RoanTaskMerge | null
  finishing?: RoanTaskFinishing | null
  last_agent_output_at?: string | null
  last_output_at?: string | null
  stall?: RoanTaskStall | null
  outputs?: RoanTaskOutput[]
  outputs_note?: RoanOutputsNote | null
  recovery_message?: string
  recovered_results?: RoanRecoveredResult[]
}
