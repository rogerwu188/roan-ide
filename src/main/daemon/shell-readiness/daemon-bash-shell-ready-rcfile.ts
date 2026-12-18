import { BASH_CWD_REPORT_BLOCK } from '../../pty/shell-startup/shell-cwd-report'
import { getPosixOmpShellWrapper } from '../../pty/shell-startup/omp-shell-wrapper'
import { ROAN_CLI_POSIX_PATH_RESTORE } from '../../../shared/shell/launch/roan-cli-shell-path'
import { MANAGED_DATA_ACCOUNT_POSIX_RESTORE } from '../../../shared/shell/launch/agents/managed-data-account-shell'
import { getPosixCodexShellLaunchPreflight } from '../../../shared/shell/launch/agents/codex-shell-function'
import { getPosixClaudeShellFunction } from '../../../shared/shell/launch/agents/claude-shell-function'
import { BASH_PROMPT_COMMAND_COMPOSITION_BLOCK } from '../../pty/shell-startup/bash-prompt-command-composition'
import {
  BASH_FEATURE_CHANNEL_BLOCK,
  SHELL_STARTUP_IDENTITY_MARKER_BLOCK
} from '../../pty/shell-startup/shell-templates'

export function getDaemonBashShellReadyRcfileContent(): string {
  return `# ROAN IDE daemon bash shell-ready wrapper
${BASH_FEATURE_CHANNEL_BLOCK}
${SHELL_STARTUP_IDENTITY_MARKER_BLOCK}
# Consume the feature channel before profiles so child processes cannot inherit the selection.
__roan_ready_marker=""
__roan_want_markers=""
__roan_has_feature ready && __roan_ready_marker=1
__roan_has_feature markers && __roan_want_markers=1
unset _roan_shell_features
unset -f __roan_has_feature
# A system bashrc may already run ble.sh; it never exports this state, so exported copies are inherited.
for __roan_ble_var in _ble_attached _ble_decode_bind_state; do
  [[ -n "\${!__roan_ble_var+set}" ]] || continue
  case "$(declare -p "$__roan_ble_var" 2>/dev/null)" in "declare -x"*) unset "$__roan_ble_var" ;; esac
done
unset __roan_ble_var
[[ -f /etc/profile ]] && source /etc/profile
if [[ -f "$HOME/.bash_profile" ]]; then
  source "$HOME/.bash_profile"
elif [[ -f "$HOME/.bash_login" ]]; then
  source "$HOME/.bash_login"
elif [[ -f "$HOME/.profile" ]]; then
  source "$HOME/.profile"
fi
# Force bracketed paste on older readline so multiline startup prompts remain one literal paste.
[[ $- == *i* ]] && bind 'set enable-bracketed-paste on' 2>/dev/null
__roan_restore_agent_teams_path() {
  [[ -n "\${ROAN_AGENT_TEAMS_SHIM_DIR:-}" ]] || return 0
  case "$PATH" in
    "\${ROAN_AGENT_TEAMS_SHIM_DIR}"|"\${ROAN_AGENT_TEAMS_SHIM_DIR}:"*) return 0 ;;
  esac
  export PATH="\${ROAN_AGENT_TEAMS_SHIM_DIR}:$PATH"
}
__roan_restore_agent_teams_path
${ROAN_CLI_POSIX_PATH_RESTORE}
# Restore the managed OpenCode config after user profiles may have replaced it.
[[ -n "\${ROAN_OPENCODE_CONFIG_DIR:-}" ]] && export OPENCODE_CONFIG_DIR="\${ROAN_OPENCODE_CONFIG_DIR}"
${MANAGED_DATA_ACCOUNT_POSIX_RESTORE}
[[ -n "\${ROAN_MIMOCODE_CONFIG_DIR:-}" ]] && export MIMOCODE_CONFIG_DIR="\${ROAN_MIMOCODE_CONFIG_DIR}"
${getPosixOmpShellWrapper()}
# Preserve the managed CODEX_HOME after user profiles.
[[ -n "\${ROAN_CODEX_HOME:-}" ]] && export CODEX_HOME="\${ROAN_CODEX_HOME}"
${getPosixCodexShellLaunchPreflight() + getPosixClaudeShellFunction()}
if [[ -n "$__roan_want_markers" || -n "$__roan_ready_marker" ]]; then
${BASH_CWD_REPORT_BLOCK}
# OSC 133 C/D clears stale agent status when a CLI exits without a stop hook.
__roan_initializing_wrapper=1
__roan_osc133_precmd() {
  local exit_code=$?
  __roan_in_prompt_command=1
  if [[ -n "\${__roan_restore_ready_ps1:-}" ]]; then
    PS1="\${PS1%'\\[\\e]777;roan-shell-ready\\a\\]'}"
    unset __roan_restore_ready_ps1
  fi
  __roan_osc133_cwd_report
  if [[ -n "\${__roan_in_command:-}" ]]; then
    printf "\\033]133;D;%s\\007" "$exit_code"
    unset __roan_in_command
  fi
  printf "\\033]133;A\\007"
  return "$exit_code"
}
__roan_osc133_preexec() {
  if [[ -n "\${__roan_prompt_status_capture_command:-}" && "$BASH_COMMAND" == "$__roan_prompt_status_capture_command" ]]; then
    unset __roan_initial_prompt
    __roan_in_legacy_prompt_wrapper=1
    return 0
  fi
  if [[ -n "\${__roan_initializing_wrapper:-}\${__roan_in_debug_capture:-}\${__roan_initial_prompt:-}\${__roan_in_prompt_dispatch:-}\${__roan_in_legacy_prompt_wrapper:-}\${__roan_in_prompt_command:-}" ]]; then
    [[ -z "\${__roan_initializing_wrapper:-}\${__roan_in_debug_capture:-}" ]] || return 0
    if [[ -n "\${__roan_initial_prompt:-}" && "$BASH_COMMAND" == "__roan_osc133_precmd" ]]; then
      unset __roan_initial_prompt; return 0
    fi
    if [[ -n "\${__roan_in_prompt_dispatch:-}" ]]; then
      [[ -n "\${__roan_dispatching_user_prompt_command:-}" ]] || return 0
      if [[ "\${FUNCNAME[1]:-}" == "__roan_run_prompt_command_array" ]]; then
        case "$BASH_COMMAND" in
          '(( __roan_exit_code == 0 ))'|'__roan_restore_prompt_status "$__roan_exit_code"'|'eval "$__roan_prompt_part"'|'eval "$__roan_final_prompt_command"'|__roan_dispatching_user_prompt_command=*|__roan_osc133_precmd|__roan_osc133_epilogue) return 0 ;;
        esac
      fi
    elif [[ "\${FUNCNAME[1]:-}" == "__roan_run_prompt_command_array" || "$BASH_COMMAND" == "__roan_run_prompt_command_array" ]]; then
      return 0
    fi
    [[ -z "\${__roan_in_legacy_prompt_wrapper:-}" || -n "\${__roan_dispatching_user_prompt_command:-}" ]] || return 0
    if [[ -n "\${__roan_in_prompt_command:-}" && "$BASH_COMMAND" == "__roan_in_debug_capture=1" ]]; then
      return 0
    fi
  fi
  case "\${FUNCNAME[1]:-}" in
    __roan_osc133_*|__roan_restore_prompt_status|__bp_*) return 0 ;;
  esac
  case "$BASH_COMMAND" in
    __roan_osc133_precmd|__roan_osc133_epilogue) return 0 ;;
    # The prefix is only special while bash-preexec prompt hooks run.
    __bp_*) [[ -n "\${__roan_in_prompt_command:-}" ]] && return 0 ;;
  esac
  __roan_run_user_debug_trap
  # Chain the framework trap captured before each prompt's lifecycle re-arm.
  if [[ -n "\${__roan_chained_debug_trap:-}" ]]; then
    eval "$__roan_chained_debug_trap" || true
  fi
  [[ -z "\${__roan_in_prompt_command:-}" ]] || return 0
  # Emit C once per foreground command, excluding prompt hooks and repeated chained-trap calls.
  [[ -z "\${__roan_in_command:-}" ]] || return 0
  # functrace subshells (e.g. PS0 $(...)) inherit this trap but cannot set __roan_in_command here.
  (( BASH_SUBSHELL == 0 )) || return 0
  printf "\\033]133;C\\007"
  __roan_in_command=1
}
# Adopt the latest user trap before reclaiming lifecycle ownership.
__roan_osc133_epilogue() {
  # functrace runs DEBUG inside the adoption helpers; keep the prompt flag set so they cannot emit C.
  __roan_adopt_outer_debug_trap
  unset __roan_in_prompt_command
  trap '__roan_osc133_preexec' DEBUG
  # Readline renders PS1 after entering raw mode; prompt hooks still run in cooked mode.
  if [[ -n "$__roan_ready_marker" ]]; then
    # Attached ble.sh (0.3+) discards Bash's own prompt output and owns the TTY, so print directly.
    if [[ -n "\${_ble_attached-}" ]]; then
      # Its first render runs this before the key decoder attaches; wait for a later prompt.
      if [[ "\${_ble_decode_bind_state:-none}" != none ]]; then
        printf "\\033]777;roan-shell-ready\\007"
        __roan_ready_marker=""
      fi
    else
      PS1="\${PS1-}"'\\[\\e]777;roan-shell-ready\\a\\]'
      __roan_restore_ready_ps1=1
      __roan_ready_marker=""
    fi
  fi
}
${BASH_PROMPT_COMMAND_COMPOSITION_BLOCK}
__roan_prepend_prompt_command "__roan_osc133_precmd"
__roan_append_prompt_command '__roan_in_debug_capture=1; __roan_prompt_had_functrace=""; if [[ -o functrace ]]; then __roan_prompt_had_functrace=1; set +T; fi; __roan_outer_debug_trap_spec="$(trap -p DEBUG)"; [[ -z "$__roan_prompt_had_functrace" ]] || set -T; unset __roan_prompt_had_functrace __roan_in_debug_capture'
__roan_append_prompt_command "__roan_osc133_epilogue"
__roan_had_functrace=""
[[ -o functrace ]] && __roan_had_functrace=1
set +T
__roan_debug_trap_spec="$(trap -p DEBUG)"
[[ -z "$__roan_had_functrace" ]] || set -T
if [[ -n "$__roan_debug_trap_spec" && "$__roan_debug_trap_spec" != "trap -- '__roan_osc133_preexec' DEBUG" ]]; then
  __roan_debug_trap_command="\${__roan_debug_trap_spec#trap -- }"
  __roan_debug_trap_command="\${__roan_debug_trap_command% DEBUG}"
  eval "__roan_user_debug_trap=$__roan_debug_trap_command"
fi
unset __roan_debug_trap_spec __roan_debug_trap_command __roan_had_functrace
unset -f __roan_normalize_prompt_command_part __roan_normalize_prompt_command __roan_prepend_prompt_command __roan_append_prompt_command
unset __roan_prompt_command_normalized
# Arm DEBUG after setup so rcfile commands cannot emit a fake lifecycle before the first prompt.
unset __roan_want_markers
__roan_initial_prompt=1
trap '__roan_osc133_preexec' DEBUG
unset __roan_initializing_wrapper
else
unset __roan_want_markers
fi
`
}
