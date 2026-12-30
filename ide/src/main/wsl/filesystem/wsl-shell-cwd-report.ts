import { POSIX_WSL_SHELL_EXIT_FUNCTION } from '../../../shared/shell/wsl/wsl-shell-exit-marker'
/**
 * A WSL bridge sh/dash/ash pane's ENV file (read once, by interactive shells only, after the login
 * profile). It first hands ENV back to the user's own value, so children see theirs, and sources it.
 * Then, inside WSL, it prefixes PS1 with the folder report; dash has no prompt hook, so the report
 * runs in a command substitution and re-encodes $PWD byte by byte every prompt. bash and busybox
 * ash (fancy prompt, on in Alpine's and Debian's builds) get it inside \\[ \\] so the invisible bytes
 * do not count toward the prompt's width; dash has no line editor to miscount, and would print \\[.
 */
export const SH_WSL_ENV_FILE = `# ROAN IDE WSL bridge sh ENV: restore the user's ENV, then report the folder (OSC 7) at each prompt.
if [ -n "\${ROAN_WSL_USER_ENV:-}" ]; then
  ENV=$ROAN_WSL_USER_ENV
  unset ROAN_WSL_USER_ENV
  # The shell expands ENV's value before reading it; a here-document does the same without
  # parsing the user's quotes as shell syntax.
  eval "IFS= read -r __roan_user_env <<__ROAN_USER_ENV_EOF
$ENV
__ROAN_USER_ENV_EOF
"
  if [ -r "$__roan_user_env" ]; then
    . "$__roan_user_env"
  fi
  unset __roan_user_env
else
  unset ENV ROAN_WSL_USER_ENV
fi
if [ -n "\${WSL_DISTRO_NAME:-}" ]; then
  __roan_wsl_cwd_report() {
    LC_ALL=C
    __roan_p=$PWD
    __roan_e=
    while [ -n "$__roan_p" ]; do
      __roan_r=\${__roan_p#?}
      __roan_c=\${__roan_p%"$__roan_r"}
      __roan_p=$__roan_r
      case $__roan_c in
        [A-Za-z0-9/._~-]) __roan_e=$__roan_e$__roan_c ;;
        *) __roan_e=$__roan_e$(printf '%%%02X' $(( $(printf '%d' "'$__roan_c") & 255 ))) ;;
      esac
    done
    printf '\\033]7;file://%s\\007' "$__roan_e"
  }
  case $PS1 in
    *__roan_wsl_cwd_report*) ;;
    *)
      if [ -n "\${BASH_VERSION:-}" ] || [ -n "\${BB_ASH_VERSION:-}" ]; then
        PS1='\\[$(__roan_wsl_cwd_report)\\]'"$PS1"
      else
        PS1='$(__roan_wsl_cwd_report)'"$PS1"
      fi
      ;;
  esac
  # \`exit\` reports its status (see the bash rcfile). Only bash has $BASHPID to skip a subshell's
  # exit; as sh it is in POSIX mode, where \`exit\` can't be a function, so an alias calls it.
  if [ -n "\${BASH_VERSION:-}" ] && ! alias exit >/dev/null 2>&1; then
${POSIX_WSL_SHELL_EXIT_FUNCTION.replace(/^/gm, '  ')}
    alias exit=__roan_wsl_exit
  fi
fi
`
