export const BASH_PROMPT_COMMAND_COMPOSITION_BLOCK = `# Finish bash-preexec's deferred install now; composing PROMPT_COMMAND would strand its install string.
# Not under function tracing: there ROAN IDE's chained DEBUG trap fires preexec during prompt hooks, pairing the wrong command.
# Not for a multi-element PROMPT_COMMAND before bash 5.1: the install rewrites only element 0, so preexec reports the later elements.
if [[ -n "\${__bp_install_string:-}" && -z "\${__bp_enable_subshells:-}" && ! -o functrace && "\${PROMPT_COMMAND[*]:-}" == *"$__bp_install_string"* ]] &&
  ! shopt -q extdebug &&
  { [[ "\${!PROMPT_COMMAND[*]}" == 0 ]] || (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); }; then
  # Its recursion guards skip the install's precmd run (the first prompt runs it) and keep this rcfile out of preexec.
  __bp_inside_precmd=1 __bp_inside_preexec=1
  eval "$__bp_install_string"
  __bp_preexec_interactive_mode=""
  __bp_inside_precmd=0 __bp_inside_preexec=0
fi
__roan_normalize_prompt_command_part() {
  local __roan_value="$1" __roan_output_name="$2" __roan_character __roan_chunk
  local __roan_value_length=\${#1} __roan_suffix_length=0 __roan_backslash_length=0
  local __roan_output_length __roan_scan_start
  while (( __roan_value_length - __roan_suffix_length >= 1024 )); do
    __roan_scan_start=$(( __roan_value_length - __roan_suffix_length - 1024 ))
    __roan_chunk="\${__roan_value:__roan_scan_start:1024}"
    case "$__roan_chunk" in
      *[!$' \\t\\n;']*) break ;;
      *) __roan_suffix_length=$(( __roan_suffix_length + 1024 )) ;;
    esac
  done
  while (( __roan_suffix_length < __roan_value_length )); do
    __roan_character="\${__roan_value: -__roan_suffix_length - 1:1}"
    case "$__roan_character" in
      ' '|$'\\t'|$'\\n'|';') __roan_suffix_length=$(( __roan_suffix_length + 1 )) ;;
      *) break ;;
    esac
  done
  __roan_output_length=$(( \${#__roan_value} - __roan_suffix_length ))
  while (( __roan_output_length - __roan_backslash_length >= 1024 )); do
    __roan_scan_start=$(( __roan_output_length - __roan_backslash_length - 1024 ))
    __roan_chunk="\${__roan_value:__roan_scan_start:1024}"
    case "$__roan_chunk" in
      *[!\\\\]*) break ;;
      *) __roan_backslash_length=$(( __roan_backslash_length + 1024 )) ;;
    esac
  done
  while (( __roan_backslash_length < __roan_output_length )); do
    __roan_character="\${__roan_value:__roan_output_length - __roan_backslash_length - 1:1}"
    [[ "$__roan_character" == '\\' ]] || break
    __roan_backslash_length=$(( __roan_backslash_length + 1 ))
  done
  # Preserve the first separator when an odd backslash run escapes it.
  if (( __roan_suffix_length > 0 && __roan_backslash_length % 2 == 1 )); then
    __roan_suffix_length=$(( __roan_suffix_length - 1 ))
    __roan_backslash_length=0
  fi
  __roan_output_length=$(( \${#__roan_value} - __roan_suffix_length ))
  __roan_value="\${__roan_value:0:__roan_output_length}"
  # Bash 4.4-5.0 scalar prompt evaluation preserves an odd terminal backslash.
  if (( __roan_suffix_length == 0 && ((BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4) || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] == 0)) && __roan_backslash_length % 2 == 1 )); then
    __roan_value="$__roan_value\\\\"
  fi
  printf -v "$__roan_output_name" '%s' "$__roan_value"
}
__roan_restore_prompt_status() {
  return "$1"
}
__roan_update_user_debug_trap() {
  local __roan_debug_trap_spec="$1" __roan_unchanged_debug_trap_spec="$2"
  local __roan_debug_trap_command
  [[ "$__roan_debug_trap_spec" != "$__roan_unchanged_debug_trap_spec" ]] || return 0
  [[ "$__roan_debug_trap_spec" != "trap -- '__roan_osc133_preexec' DEBUG" ]] || return 0
  if [[ -z "$__roan_debug_trap_spec" ]]; then
    __roan_user_debug_trap=""
    unset __roan_chained_debug_trap
    return 0
  fi
  __roan_debug_trap_command="\${__roan_debug_trap_spec#trap -- }"
  __roan_debug_trap_command="\${__roan_debug_trap_command% DEBUG}"
  eval "__roan_user_debug_trap=$__roan_debug_trap_command"
  unset __roan_chained_debug_trap
}
__roan_run_user_debug_trap() {
  if [[ -n "\${__roan_user_debug_trap:-}" ]]; then
    eval "$__roan_user_debug_trap" || true
  fi
}
__roan_adopt_outer_debug_trap() {
  local __roan_debug_trap_spec="\${__roan_outer_debug_trap_spec:-}"
  unset __roan_outer_debug_trap_spec
  __roan_update_user_debug_trap "$__roan_debug_trap_spec" "trap -- '__roan_osc133_preexec' DEBUG"
}
__roan_run_prompt_command_array() {
  local __roan_exit_code="\${__roan_prompt_status:-$?}" __roan_prompt_part __roan_prompt_index __roan_user_count
  local __roan_suffix_part
  local __roan_final_prompt_command
  local __roan_in_prompt_dispatch=1 __roan_dispatching_user_prompt_command=""
  unset __roan_prompt_status
  __roan_adopt_outer_debug_trap
  trap '__roan_osc133_preexec' DEBUG
  for __roan_prompt_part in "\${__roan_prompt_command_prefix[@]+"\${__roan_prompt_command_prefix[@]}"}"; do
    if (( __roan_exit_code == 0 )); then
      eval "$__roan_prompt_part"
    else
      __roan_restore_prompt_status "$__roan_exit_code" || eval "$__roan_prompt_part"
    fi
  done
  __roan_user_count=0
  for __roan_prompt_part in "\${__roan_prompt_command_array[@]+"\${__roan_prompt_command_array[@]}"}"; do
    __roan_user_count=$(( __roan_user_count + 1 ))
  done
  for (( __roan_prompt_index = 0; __roan_prompt_index + 1 < __roan_user_count; __roan_prompt_index++ )); do
    __roan_prompt_part="\${__roan_prompt_command_array[__roan_prompt_index]}"
    __roan_dispatching_user_prompt_command=1
    if (( __roan_exit_code == 0 )); then
      eval "$__roan_prompt_part"
    else
      __roan_restore_prompt_status "$__roan_exit_code" || eval "$__roan_prompt_part"
    fi
    __roan_dispatching_user_prompt_command=""
  done
  if (( __roan_user_count > 0 )); then
    __roan_prompt_part="\${__roan_prompt_command_array[__roan_user_count - 1]}"
    # Why: keep the final user hook and ROAN IDE suffixes in one status-preserving eval.
    __roan_final_prompt_command='eval "$__roan_prompt_part"'
    for __roan_suffix_part in "\${__roan_prompt_command_suffix[@]+"\${__roan_prompt_command_suffix[@]}"}"; do
      __roan_final_prompt_command+=$'\\n'"$__roan_suffix_part"
    done
    __roan_dispatching_user_prompt_command=1
    if (( __roan_exit_code == 0 )); then
      eval "$__roan_final_prompt_command"
    else
      __roan_restore_prompt_status "$__roan_exit_code" || eval "$__roan_final_prompt_command"
    fi
    __roan_dispatching_user_prompt_command=""
  else
    for __roan_prompt_part in "\${__roan_prompt_command_suffix[@]+"\${__roan_prompt_command_suffix[@]}"}"; do
      if (( __roan_exit_code == 0 )); then
        eval "$__roan_prompt_part"
      else
        __roan_restore_prompt_status "$__roan_exit_code" || eval "$__roan_prompt_part"
      fi
    done
  fi
  return "$__roan_exit_code"
}
__roan_finish_legacy_prompt_dispatch() {
  local __roan_suffix_part
  if [[ -n "\${__roan_in_prompt_command:-}" ]]; then
    for __roan_suffix_part in "\${__roan_prompt_command_suffix[@]+"\${__roan_prompt_command_suffix[@]}"}"; do
      eval "$__roan_suffix_part"
    done
  fi
}
__roan_normalize_prompt_command() {
  [[ -z "\${__roan_prompt_command_normalized:-}" ]] || return 0
  local __roan_prompt_part
  local -a __roan_normalized=()
  for __roan_prompt_part in "\${PROMPT_COMMAND[@]+"\${PROMPT_COMMAND[@]}"}"; do
    __roan_normalize_prompt_command_part "$__roan_prompt_part" __roan_prompt_part
    [[ -n "$__roan_prompt_part" ]] && __roan_normalized+=("$__roan_prompt_part")
  done
  __roan_prompt_command_normalized=1
  if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then
    PROMPT_COMMAND=("\${__roan_normalized[@]+"\${__roan_normalized[@]}"}")
  else
    __roan_prompt_command_array=("\${__roan_normalized[@]+"\${__roan_normalized[@]}"}")
    __roan_prompt_command_prefix=()
    __roan_prompt_command_suffix=()
    unset PROMPT_COMMAND
    # Why: PID scope distinguishes legacy prompt dispatch from ordinary user command text.
    __roan_prompt_status_variable="__roan_prompt_status_$$"
    __roan_prompt_status_capture_command="$__roan_prompt_status_variable=\\$?"
    __roan_prompt_status_value="\\\${$__roan_prompt_status_variable}"
    # Why: a changed DEBUG trap misses the capture command, and bash <= 4.3 reverts traps set in functions.
    PROMPT_COMMAND="$__roan_prompt_status_capture_command; __roan_in_legacy_prompt_wrapper=1; __roan_prompt_status=$__roan_prompt_status_value"'; __roan_prompt_had_functrace=""; if [[ -o functrace ]]; then __roan_prompt_had_functrace=1; set +T; fi; __roan_outer_debug_trap_spec="$(trap -p DEBUG)"; [[ -z "$__roan_prompt_had_functrace" ]] || set -T; unset __roan_prompt_had_functrace; __roan_run_prompt_command_array; __roan_finish_legacy_prompt_dispatch; trap __roan_osc133_preexec DEBUG; unset __roan_in_legacy_prompt_wrapper'
  fi
}
__roan_prepend_prompt_command() {
  local command="$1"
  __roan_normalize_prompt_command
  if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then
    PROMPT_COMMAND=("$command" "\${PROMPT_COMMAND[@]+"\${PROMPT_COMMAND[@]}"}")
  else
    __roan_prompt_command_prefix=("$command" "\${__roan_prompt_command_prefix[@]+"\${__roan_prompt_command_prefix[@]}"}")
  fi
}
__roan_append_prompt_command() {
  local command="$1"
  __roan_normalize_prompt_command
  if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then
    PROMPT_COMMAND+=("$command")
  else
    __roan_prompt_command_suffix+=("$command")
  fi
}`
