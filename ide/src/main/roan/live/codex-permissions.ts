import type { AgentChatPermissionChoice } from '../../../shared/agent-launch/permissions/agent-chat-permission-values'
import { codexStructuredPermissionPolicy } from '../../../shared/agent-launch/permissions/codex-permission-policy'
import { record } from './live-protocol'
import type { Arguments } from './worktree'
import { localToolDecision, type LocalPermissionMode } from './local-permissions'
import type { CodexSandboxPolicy } from '../../codex/structured/launch/codex-structured-sandbox-policy'

// The live worktree has no extra writable roots. Worker configuration cannot add any.
export function liveAutoSandbox(): CodexSandboxPolicy {
  return {
    type: 'workspaceWrite',
    writableRoots: [],
    networkAccess: false,
    excludeTmpdirEnvVar: true,
    excludeSlashTmp: true
  }
}

export function codexLocalPermissions() {
  let mode: LocalPermissionMode = 'ask'
  let selection = new AbortController()
  function select(next: LocalPermissionMode) {
    if (next === mode) {
      return
    }
    mode = next
    // Revoke waiting approvals, without interrupting tools that already started.
    selection.abort()
    selection = new AbortController()
  }
  function setLocalToolPermission(value: AgentChatPermissionChoice) {
    // A permission pick alone never leaves Plan. A non-plan turn will carry the saved choice.
    if (mode !== 'plan') {
      select(value === 'full-access' || value === 'auto' ? value : 'ask')
    }
  }

  function applyRequest(params?: Arguments) {
    // Only the desktop's outgoing selection can grant a local dynamic tool access.
    // Each turn carries its own policy. A missing or incomplete one falls back to Ask.
    const sandbox = record(params?.sandboxPolicy) ? params.sandboxPolicy.type : params?.sandbox
    const full = sandbox === 'dangerFullAccess' || sandbox === 'danger-full-access'
    const workspace = sandbox === 'workspaceWrite' || sandbox === 'workspace-write'
    const plan = record(params?.collaborationMode) && params.collaborationMode.mode === 'plan'
    const next = plan
      ? 'plan'
      : full && params?.approvalPolicy === 'never'
        ? 'full-access'
        : workspace &&
            params?.approvalPolicy === 'on-request' &&
            params.approvalsReviewer === 'auto_review'
          ? 'auto'
          : 'ask'
    select(next)
  }
  // The thread response describes a sandbox on the worker. The session must instead
  // restore the policy governing this connection's local dynamic tools.
  function threadReply(value: unknown) {
    if (!record(value) || !record(value.thread)) {
      return value
    }
    const selected = mode === 'full-access' || mode === 'auto' ? mode : 'ask'
    const sandbox =
      selected === 'full-access'
        ? { type: 'dangerFullAccess' }
        : selected === 'auto'
          ? liveAutoSandbox()
          : { type: 'readOnly' }
    return { ...value, ...codexStructuredPermissionPolicy(selected), sandbox }
  }

  return {
    applyRequest,
    setLocalToolPermission,
    threadReply,
    check(local: boolean, tool: string, args: Arguments) {
      return { decision: localToolDecision(mode, local, tool, args), pick: selection.signal }
    }
  }
}
