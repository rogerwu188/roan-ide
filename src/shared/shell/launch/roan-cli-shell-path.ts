// Login profiles can rebuild PATH; re-add ROAN IDE's CLI first and ROAN IDE's own agent copies last.
export const ROAN_CLI_POSIX_PATH_RESTORE = `if [ -n "\${ROAN_CLI_BIN_DIR:-}" ]; then
  case "\${PATH:-}" in
    "$ROAN_CLI_BIN_DIR"|"$ROAN_CLI_BIN_DIR":*) ;;
    *) export PATH="$ROAN_CLI_BIN_DIR\${PATH:+:$PATH}" ;;
  esac
fi
if [ -n "\${ROAN_MANAGED_AGENT_PATH:-}" ]; then
  case ":\${PATH:-}:" in
    *":$ROAN_MANAGED_AGENT_PATH:"*) ;;
    *) export PATH="\${PATH:+$PATH:}$ROAN_MANAGED_AGENT_PATH" ;;
  esac
fi`

// Fish equivalent of ROAN_CLI_POSIX_PATH_RESTORE; never uses bare fish_add_path (which mutates universal $fish_user_paths).
export const ROAN_CLI_FISH_PATH_RESTORE = `if set -q ROAN_CLI_BIN_DIR; and test -n "$ROAN_CLI_BIN_DIR"
  if not set -q PATH[1]; or test "x$PATH[1]" != "x$ROAN_CLI_BIN_DIR"
    set -l _roan_path_rest
    for _roan_path_entry in $PATH
      if test "x$_roan_path_entry" != "x$ROAN_CLI_BIN_DIR"
        set -a _roan_path_rest "$_roan_path_entry"
      end
    end
    set -gx PATH "$ROAN_CLI_BIN_DIR" $_roan_path_rest
  end
end
if set -q ROAN_MANAGED_AGENT_PATH
  for _roan_agent_dir in $ROAN_MANAGED_AGENT_PATH
    if test -n "$_roan_agent_dir"; and not contains -- "$_roan_agent_dir" $PATH
      set -gx PATH $PATH "$_roan_agent_dir"
    end
  end
end`
