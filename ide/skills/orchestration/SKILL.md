---
name: orchestration
description: >-
  Run work in separate ROAN IDE worker agents and get their results back. Use when
  the user invokes /orchestration, asks for ROAN IDE workers or supervision
  (monitor, task DAGs, ask/reply, decision gates), or asks to split,
  parallelize or fan out code changes across agents, worktrees or branches;
  use ROAN IDE workers for those. Also use when the work needs a different agent
  (such as Codex from Claude) or its own ROAN IDE workspace: "Have Codex (or
  Claude) review this and report back" means an ROAN IDE worker of that agent.
  Also use when you are a dispatched worker (a prompt with Task and Dispatch
  IDs: ask, worker_done). Unless the user asks for ROAN IDE workers or a named
  agent, searches, reads and research in your workspace stay with your own
  subagents, even in parallel. Use `roan-cli` to hand work off
  with nothing expected back ("hand off", "handover", "give this to another
  agent", "another worktree"), and for terminal control, shell commands,
  worktree management, and reading or waiting on terminals.
---

# ROAN IDE Orchestration

This discovery stub loads the version-matched guide from the ROAN IDE executable used for this session.

Never substitute a non-ROAN IDE subagent tool when the user asked for ROAN IDE orchestration.

## Resolve the CLI for this session

Choose the executable once and reuse it for every later command:

- If the `ROAN_CLI_COMMAND` environment variable is set, use its value. ROAN IDE exports it
  in sessions it starts when it knows their executable, such as WSL terminals and agent
  chats.
- Otherwise, in a dev checkout whose session exposes `ROAN_DEV_REPO_ROOT`, use `roan-dev`.
- Otherwise, on Linux outside an ROAN IDE-managed terminal, use `roan-ide`. Never run bare
  `roan` there — outside ROAN IDE's terminals it normally resolves to the
  GNOME ROAN IDE screen reader (`/usr/bin/roan`) and starts speech on the user's machine.
- Otherwise, use `roan`.

Below, `ROAN` is a placeholder for the executable you resolved. Substitute it before
running anything; do not create a shell variable or run `ROAN` literally. This works the
same way in POSIX shells, PowerShell, and cmd.exe.

If the selected executable cannot run, report its exact error and stop. Do not fall through
to another executable, which could silently target a different ROAN IDE build. Exception: on
Windows, when `ROAN_CLI_COMMAND` or `ROAN_TERMINAL_HANDLE` is set (ROAN IDE supplied the
executable), a sandboxed shell that reports it as not recognized or access denied before
ROAN IDE itself runs cannot read ROAN IDE's install. Re-run that command, and later ROAN IDE commands,
with escalated permissions before giving up.

## Load the version-matched guide before running ROAN IDE commands

```text
ROAN skills get orchestration
```

That prints the compact, version-matched guide for the exact binary that will handle your
next commands. It covers the normal local coordinator loop and dispatched-worker
obligations. For a conditional action gate such as remote placement, uncertain release
recovery, or expanded DAG work, load only the reference that gate names with
`ROAN skills get orchestration --reference references/<file>.md`
(`--references` lists the names). If that binary rejects `--reference`, run
`ROAN skills get orchestration --full` and read the named bundled reference before acting.

Use the selected executable's `--help` for commands or flags the guide does not cover. A
`runtime_unavailable` error is usually transient while ROAN IDE is busy or restarting: wait a few
seconds and retry the command. Before retrying a command that changes something, check whether
it already took effect, and reuse any request ID the error names. `ROAN open` can bring ROAN IDE's
window to the front over the user's work, so never run it to retry a failed command. Run it only
when the user asks, or when ROAN IDE is really not running: `ROAN status --json` reports
`result.app.running: false` and no `result.app.restarting`, or every command, `ROAN status` included, still cannot connect
after about 30 seconds of retries. If a command fails with `runtime_access_denied`, your
sandbox blocked the connection: re-run it with escalated permissions, and do not run
`ROAN open` or restart ROAN IDE. If `skills get` is unknown,
explain that updating ROAN IDE restores the guide; use `--help` for read-only discovery and do not
guess unsupported commands.
