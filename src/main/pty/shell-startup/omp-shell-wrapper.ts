// Typed OMP needs ROAN IDE's status extension explicitly; preserve PI_CODING_AGENT_DIR as the user's mutable auth/config/session home.

const OMP_SUBCOMMANDS = [
  '__complete',
  'acp',
  'agents',
  'auth-broker',
  'auth-gateway',
  'bench',
  'commit',
  'completions',
  'config',
  'dry-balance',
  'gallery',
  'grep',
  'grievances',
  'install',
  'join',
  'models',
  'plugin',
  'read',
  'say',
  'search',
  'setup',
  'shell',
  'ssh',
  'stats',
  'tiny-models',
  'token',
  'ttsr',
  'update',
  'usage',
  'worktree',
  'q',
  'wt'
] as const

export function getPosixOmpShellWrapper(): string {
  const subcommands = OMP_SUBCOMMANDS.map((value) => `'${value}'`).join('|')
  return `# Why: OMP does not auto-load ROAN IDE's managed status extension; wrap only
# interactive launch invocations so subcommands such as \`omp config\` keep
# their normal argv shape.
__roan_omp_should_skip_extension() {
  case "\${1:-}" in
    'help'|'--help'|'-h'|'--version'|'-v') return 0 ;;
    ${subcommands}) return 0 ;;
  esac
  return 1
}
__roan_omp_cwd_is_usable() {
  local __roan_physical_cwd
  [[ -x . ]] || return 1
  if [[ -n "\${PWD:-}" && -d "\${PWD:-}" ]]; then
    [[ "\${PWD}" -ef . ]]
  else
    # Why compare the path: shell builtins can print a cached path for a deleted cwd.
    __roan_physical_cwd="$(builtin pwd -P 2>/dev/null)" || return 1
    [[ -d "$__roan_physical_cwd" && "$__roan_physical_cwd" -ef . ]]
  fi
}
__roan_omp_invoke() {
  local __roan_use_extension="$1"
  shift
  if [[ $__roan_use_extension -eq 1 && -n "\${ROAN_OMP_STATUS_EXTENSION:-}" && -f "\${ROAN_OMP_STATUS_EXTENSION}" ]]; then
    if [[ "\${1:-}" == "launch" ]]; then
      shift
      command omp launch --extension "\${ROAN_OMP_STATUS_EXTENSION}" "$@"
    else
      command omp --extension "\${ROAN_OMP_STATUS_EXTENSION}" "$@"
    fi
  else
    command omp "$@"
  fi
}
__roan_omp() {
  local __roan_use_extension=1
  __roan_omp_should_skip_extension "\${1:-}" && __roan_use_extension=0
  if ! __roan_omp_cwd_is_usable; then
    local __roan_logical_cwd="\${PWD:-\${ROAN_WORKTREE_PATH:-\${ROAN_ROOT_PATH:-}}}"
    # Why: a restored shell can retain the deleted directory inode after its path is recreated.
    (
      if [[ -z "$__roan_logical_cwd" ]]; then
        printf 'ROAN IDE: OMP cannot start because no terminal working directory is available. Open a new terminal in an existing directory.\\n' >&2
        return 1
      fi
      if ! builtin cd -P -- "$__roan_logical_cwd" 2>/dev/null; then
        printf 'ROAN IDE: OMP cannot access the terminal working directory "%s". Open a new terminal in an existing directory.\\n' "$__roan_logical_cwd" >&2
        return 1
      fi
      __roan_omp_invoke "$__roan_use_extension" "$@"
    )
  else
    __roan_omp_invoke "$__roan_use_extension" "$@"
  fi
}
if [[ -n "\${ROAN_OMP_STATUS_EXTENSION:-}" ]]; then
  # Why the function reserved word: it suppresses alias expansion of the name, which
  # an \`alias omp\` otherwise rewrites at parse time, aborting the rest of the file.
  function omp { __roan_omp "$@"; }
fi
`
}

export function getPowerShellOmpShellWrapper(): string {
  const subcommands = OMP_SUBCOMMANDS.map((value) => `'${value}'`).join(', ')
  return `# Why: OMP does not auto-load ROAN IDE's managed status extension; wrap only
# interactive launch invocations so subcommands such as \`omp config\` keep
# their normal argv shape.
function Global:__RoanOmpShouldSkipExtension {
    param([string]$Name)
    $skip = @("help", "--help", "-h", "--version", "-v") + @(${subcommands})
    return $skip -contains $Name
}
if ($env:ROAN_OMP_STATUS_EXTENSION) {
    function Global:omp {
        $roanUseExtension = -not (__RoanOmpShouldSkipExtension -Name ([string]($args[0])))
        $roanStatus = 0
        $roanCommand = Get-Command omp -CommandType Application,ExternalScript -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $roanCommand) {
            Write-Error "omp executable not found"
            $roanStatus = 127
        } elseif ($roanUseExtension -and $env:ROAN_OMP_STATUS_EXTENSION -and
            (Test-Path -LiteralPath $env:ROAN_OMP_STATUS_EXTENSION)) {
            if ($args.Count -gt 0 -and $args[0] -eq "launch") {
                $roanLaunchArgs = @($args | Select-Object -Skip 1)
                & $roanCommand.Source launch --extension $env:ROAN_OMP_STATUS_EXTENSION @roanLaunchArgs
            } else {
                & $roanCommand.Source --extension $env:ROAN_OMP_STATUS_EXTENSION @args
            }
            $roanStatus = $LASTEXITCODE
        } else {
            & $roanCommand.Source @args
            $roanStatus = $LASTEXITCODE
        }

        $global:LASTEXITCODE = $roanStatus
    }
}
`
}
