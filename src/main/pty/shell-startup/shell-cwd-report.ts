// Encode only on folder changes; re-send each prompt so a child shell's report cannot stick.
export const BASH_CWD_REPORT_BLOCK = `__roan_osc133_cwd_report() {
  if [[ -n "\${MSYSTEM:-}" && -z "\${WSL_DISTRO_NAME:-}" ]]; then
    # Virtual MSYS mounts need a native path probe; never publish them as Windows root folders.
    case "$PWD" in /[A-Za-z]|/[A-Za-z]/*|//*) ;; *) return 0 ;; esac
  fi
  if [[ "$PWD" != "\${__roan_cwd_reported-}" ]]; then
    __roan_cwd_reported=$PWD
    local LC_ALL=C __roan_e= __roan_c __roan_i
    for (( __roan_i = 0; __roan_i < \${#PWD}; __roan_i++ )); do
      __roan_c=\${PWD:__roan_i:1}
      case $__roan_c in
        [A-Za-z0-9/._~-]) __roan_e+=$__roan_c ;;
        *) builtin printf -v __roan_c '%d' "'$__roan_c"; builtin printf -v __roan_c '%%%02X' $(( __roan_c & 255 )); __roan_e+=$__roan_c ;;
      esac
    done
    if [[ -n "\${MSYSTEM:-}" && -z "\${WSL_DISTRO_NAME:-}" && "$__roan_e" != //* ]]; then
      __roan_e="/\${__roan_e:1:1}:/\${__roan_e:3}"
    fi
    __roan_cwd_encoded=$__roan_e
  fi
  builtin printf '\\033]7;file://localhost%s\\007' "\${__roan_cwd_encoded-}"
}`

export const ZSH_CWD_REPORT_BLOCK = `__roan_cwd_report() {
  builtin emulate -L zsh
  builtin setopt no_multibyte
  if [[ $PWD != \${__roan_cwd_reported-} ]]; then
    builtin typeset -g __roan_cwd_reported=$PWD
    local __roan_e= __roan_c __roan_i
    for (( __roan_i = 1; __roan_i <= $#PWD; __roan_i++ )); do
      __roan_c=$PWD[__roan_i]
      case $__roan_c in
        ([A-Za-z0-9/._~-]) __roan_e+=$__roan_c ;;
        (*) builtin printf -v __roan_c '%d' "'$__roan_c"; builtin printf -v __roan_c '%%%02X' $(( __roan_c & 255 )); __roan_e+=$__roan_c ;;
      esac
    done
    builtin typeset -g __roan_cwd_encoded=$__roan_e
  fi
  builtin printf '\\033]7;file://localhost%s\\007' "\${__roan_cwd_encoded-}"
}`
