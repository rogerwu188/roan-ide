export type ControllerCommand =
  | { kind: 'view' | 'refresh' | 'check' | 'handover' }
  | { kind: 'take'; confirmedSequence?: number }
  | { kind: 'interval'; minutes: number }
  | { kind: 'message'; text: string }

export type ControllerScope = { project: string; expectedOwner: string }
export type ControllerMessage = {
  id: string
  role: 'user' | 'assistant' | 'switch'
  text: string
  at: number
}

export type ControllerView = {
  state: 'disabled' | 'unknown' | 'vacant' | 'active' | 'expired' | 'handed_over'
  sequence: number
  mine: boolean
  busy: boolean
  minutes: number
  member?: string
  client?: 'claude_desktop' | 'roan_ide' | 'pool'
  model?: string
  seen?: string
  deadline?: string
  next?: string
  note?: string
  awaiting?: string
  goal?: string
  messages: ControllerMessage[]
  issue?: 'stale' | 'busy' | 'connection' | 'access' | 'conflict' | 'model' | 'paused' | 'brief'
}

export type ControllerApi = {
  controller?(scope: ControllerScope, command: ControllerCommand): Promise<ControllerView>
  onControllerChanged?(listener: (scope: ControllerScope) => void): () => void
}
