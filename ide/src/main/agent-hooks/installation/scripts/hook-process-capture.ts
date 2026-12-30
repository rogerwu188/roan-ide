/** Capture before ROAN IDE inserts its managed-script shell. */
export const HOOK_PARENT_CAPTURE = 'ROAN_HOOK_AGENT_PID="${PPID:-}"; export ROAN_HOOK_AGENT_PID; '

const DARWIN_PS_CAPTURE = [
  '    roan_agent_cmdline=$(exec /bin/ps -p "$roan_agent_pid" -o ppid=,args= 2>/dev/null)',
  '    roan_agent_cmdline=${roan_agent_cmdline#"${roan_agent_cmdline%%[! ]*}"}',
  '    roan_agent_ppid=${roan_agent_cmdline%% *}',
  '    roan_agent_cmdline=${roan_agent_cmdline#* }',
  '    roan_agent_cmdline=${roan_agent_cmdline#"${roan_agent_cmdline%%[! ]*}"}',
  // Match the shell on argv[0] only: an agent's prompt in its args can quote this wrapper.
  '    case "${roan_agent_cmdline%% *}" in sh|*/sh|dash|*/dash|bash|*/bash|zsh|*/zsh)',
  '      case "$roan_agent_cmdline" in *ROAN_HOOK_AGENT_PID=*)',
  '        case "$roan_agent_ppid" in ""|0|1|*[!0-9]*) ;; *) roan_agent_pid=$roan_agent_ppid ;; esac ;; esac ;; esac',
  // Match the host probe's timezone when comparing local-time lstart strings.
  '    roan_agent_start=$(TZ=UTC0 LC_ALL=C exec /bin/ps -p "$roan_agent_pid" -o lstart= 2>/dev/null)',
  '    roan_agent_start=${roan_agent_start#"${roan_agent_start%%[! ]*}"}',
  '    roan_agent_start=${roan_agent_start%"${roan_agent_start##*[! ]}"}',
  '    [ -z "$roan_agent_start" ] || roan_agent_process="{\\"pid\\":$roan_agent_pid,\\"platform\\":\\"darwin\\",\\"startTime\\":\\"$roan_agent_start\\"}"'
]

/** Linux reads /proc; macOS needs ps. With `reuseOnToolEvents`, a tool event (`roan_hook_tool_event`, set by
 *  the hook script) takes the pane's last ps answer for the same PID and launch; every other event asks ps
 *  again (Claude sends SessionStart first and Antigravity sends PreInvocation first), so a reused PID never
 *  inherits an old answer. Needs `buildPosixHookMetadataCacheLines` first. */
export function buildHookProcessCapture(
  options: { reuseOnToolEvents?: boolean; createCacheFile?: boolean } = {}
): string[] {
  const writeGuard = options.createCacheFile
    ? '[ -z "$roan_agent_cache" ] || { [ ! -f "$roan_agent_cache" ] && [ -z "$roan_agent_record" ]; }'
    : '[ ! -f "$roan_agent_cache" ]'
  const darwin = options.reuseOnToolEvents
    ? [
        '    roan_agent_cache= roan_agent_cached= roan_agent_header= roan_agent_key="$roan_agent_pid ${#ROAN_AGENT_LAUNCH_TOKEN}:${ROAN_AGENT_LAUNCH_TOKEN:-}"',
        // The pane's header cache file holds the record as its second line.
        '    if roan_hook_cache_file; then',
        '      roan_agent_cache=$roan_hook_cache_path',
        '      roan_hook_cache_read',
        '      roan_agent_header=$roan_hook_cache_line roan_agent_cached=$roan_hook_cache_agent',
        '    fi',
        `    case "\${roan_hook_tool_event:-}:$roan_agent_cached" in "1:$roan_agent_key {\\"pid\\":$roan_agent_pid,\\"platform\\":\\"darwin\\",\\"startTime\\":\\""?*'"}') roan_agent_process=\${roan_agent_cached#"$roan_agent_key "} ;; esac`,
        '    if [ -z "$roan_agent_process" ]; then',
        ...DARWIN_PS_CAPTURE.map((line) => `  ${line}`),
        // Only the hook's own caller (an unwrapped shell's PID is new on every run), and never over another
        // live agent sharing the pane, which would evict it on every switch.
        '      roan_agent_owner=${roan_agent_cached%% *}',
        '      case "$roan_agent_owner" in ""|*[!0-9]*|"$roan_agent_pid") ;; *) ! kill -0 "$roan_agent_owner" 2>/dev/null || roan_agent_cache= ;; esac',
        // A failed ps empties the record, so a later tool event can't reuse another process's answer.
        '      roan_agent_record=${roan_agent_process:+"$roan_agent_key $roan_agent_process"}',
        `      ${writeGuard} || [ "$roan_agent_pid" != "\${ROAN_HOOK_AGENT_PID:-}" ] || [ "$roan_agent_cached" = "$roan_agent_record" ] || roan_hook_cache_write "$roan_agent_cache" "$roan_agent_header" "$roan_agent_record"`,
        '    fi'
      ]
    : DARWIN_PS_CAPTURE
  return [
    'roan_agent_process= roan_agent_pid="${ROAN_HOOK_AGENT_PID:-}"',
    // Field 2 after the command name is ppid; field 20 is the start time in clock ticks since boot.
    'roan_agent_stat_fields() { roan_agent_ppid=${2-}; roan_agent_start=${20-}; }',
    '[ -z "${ROAN_PANE_KEY:-}" ] || case "$roan_agent_pid" in ""|*[!0-9]*) ;; *)',
    '  if [ -r "/proc/$roan_agent_pid/stat" ]; then',
    '    roan_agent_stat= roan_agent_line= roan_agent_boot= roan_agent_start= roan_agent_ppid= roan_agent_cmdline=',
    // Read to EOF: a command name may contain a newline, and the strip below takes the last ") ".
    '    while IFS= read -r roan_agent_line || [ -n "$roan_agent_line" ]; do roan_agent_stat="$roan_agent_stat$roan_agent_line "; roan_agent_line=; done 2>/dev/null < "/proc/$roan_agent_pid/stat"',
    '    roan_agent_stat_fields ${roan_agent_stat##*) }',
    // agy runs hooks via `sh -c`; a shell that forks for it leaves $PPID on that short-lived wrapper.
    '    case "${roan_agent_stat%%) *}" in *" (sh"|*" (dash"|*" (bash"|*" (zsh")',
    '      while IFS= read -r roan_agent_line || [ -n "$roan_agent_line" ]; do roan_agent_cmdline="$roan_agent_cmdline$roan_agent_line "; roan_agent_line=; done 2>/dev/null < "/proc/$roan_agent_pid/cmdline"',
    '      case "$roan_agent_cmdline" in *ROAN_HOOK_AGENT_PID=*)',
    '        case "$roan_agent_ppid" in ""|0|1|*[!0-9]*) ;; *)',
    '          if [ -r "/proc/$roan_agent_ppid/stat" ]; then',
    '            roan_agent_pid=$roan_agent_ppid roan_agent_stat= roan_agent_line= roan_agent_start=',
    '            while IFS= read -r roan_agent_line || [ -n "$roan_agent_line" ]; do roan_agent_stat="$roan_agent_stat$roan_agent_line "; roan_agent_line=; done 2>/dev/null < "/proc/$roan_agent_pid/stat"',
    '            roan_agent_stat_fields ${roan_agent_stat##*) }',
    '          fi ;; esac ;; esac ;; esac',
    '    IFS= read -r roan_agent_boot 2>/dev/null < /proc/sys/kernel/random/boot_id',
    '    case "$roan_agent_start" in ""|*[!0-9]*) ;; *)',
    '      [ -z "$roan_agent_boot" ] || roan_agent_process="{\\"pid\\":$roan_agent_pid,\\"platform\\":\\"linux\\",\\"startTime\\":\\"$roan_agent_boot:$roan_agent_start\\"}" ;; esac',
    // Bash sets OSTYPE on macOS; other shells still ask uname.
    '  elif case "${OSTYPE-}" in darwin*) ;; *) [ "$(uname -s 2>/dev/null)" = Darwin ] ;; esac; then',
    ...darwin,
    '  fi ;;',
    'esac',
    ...buildHookTmuxPaneCapture()
  ]
}

/** A tmux pane's own server, socket and pane id: a hook from inside tmux names a conversation its
 *  server, not the ROAN IDE pane, keeps alive; also a lookup hint for the host's attachment check. */
export function buildHookTmuxPaneCapture(): string[] {
  return [
    'roan_tmux_pane=',
    'case "${TMUX_PANE:-}" in %[0-9]*) [ -z "${TMUX:-}" ] || roan_tmux_pane="$TMUX_PANE ${TMUX%,*,*}" ;; esac',
    '[ "$roan_tmux_pane" != "${ROAN_INHERITED_TMUX:-}" ] || roan_tmux_pane='
  ]
}
