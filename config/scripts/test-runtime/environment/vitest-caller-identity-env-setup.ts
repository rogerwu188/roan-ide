// Clear the launching terminal’s inherited ROAN IDE identity so test branches depend on fixture env, not which agent launched runner.
// Clear the launching terminal's identity too: macOS /etc/zshrc and /etc/bashrc source /etc/{zsh,bash}rc_$TERM_PROGRAM.
for (const name of [
  'ROAN_AGENT_SESSION_ID',
  'ROAN_STRUCTURED_SESSION',
  'ROAN_WORKTREE_ID',
  'ROAN_WORKSPACE_ID',
  'ROAN_RUNTIME_SOURCE_ID',
  'ROAN_RUNTIME_SOURCE_INCARNATION',
  'ROAN_RUNTIME_SOURCE_PROFILE_PATH',
  'TERM_PROGRAM',
  'TERM_PROGRAM_VERSION',
  'TERM_SESSION_ID'
]) {
  delete process.env[name]
}
