import { basename, win32 as pathWin32 } from 'node:path'

export const POSIX_SHELL_STARTUP_COMMAND_ENV = 'ROAN_POSIX_SHELL_STARTUP_COMMAND'

export function supportsPosixShellStartupCommand(shellPath: string): boolean {
  const shellName = pathWin32.basename(basename(shellPath)).toLowerCase()
  return shellName === 'bash' || shellName === 'zsh' || shellName === 'fish'
}

export function getBashStartupCommandPromptBlock(): string {
  return `if [[ \${${POSIX_SHELL_STARTUP_COMMAND_ENV}+present} == present ]]; then
  __roan_remove_startup_command_prompt_hook() {
    local __roan_item
    local -a __roan_remaining=()
    if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then
      for __roan_item in "\${PROMPT_COMMAND[@]+"\${PROMPT_COMMAND[@]}"}"; do
        [[ "$__roan_item" == "__roan_run_startup_command" ]] || __roan_remaining+=("$__roan_item")
      done
      PROMPT_COMMAND=("\${__roan_remaining[@]+"\${__roan_remaining[@]}"}")
    else
      for __roan_item in "\${__roan_prompt_command_suffix[@]+"\${__roan_prompt_command_suffix[@]}"}"; do
        [[ "$__roan_item" == "__roan_run_startup_command" ]] || __roan_remaining+=("$__roan_item")
      done
      __roan_prompt_command_suffix=("\${__roan_remaining[@]+"\${__roan_remaining[@]}"}")
    fi
  }
  __roan_run_startup_command() {
    __roan_in_startup_command=1
    local __roan_command="$${POSIX_SHELL_STARTUP_COMMAND_ENV}" __roan_status
    unset ${POSIX_SHELL_STARTUP_COMMAND_ENV}
    __roan_remove_startup_command_prompt_hook
    unset -f __roan_remove_startup_command_prompt_hook
    builtin history -s "$__roan_command" 2>/dev/null || true
    builtin printf '%s\n' "$__roan_command"
    __roan_in_command=1
    builtin printf "\\033]133;C\\007"
    eval "$__roan_command"
    __roan_status=$?
    builtin printf "\\033]133;D;%s\\007" "$__roan_status"
    unset -f __roan_run_startup_command
    # Why last: functrace runs DEBUG before every statement here, and only the flag keeps it from emitting C.
    unset __roan_in_command __roan_in_startup_command
  }
  __roan_append_prompt_command "__roan_run_startup_command"
fi`
}
