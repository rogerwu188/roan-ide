# Low-level topology

```text
ROAN terminal create --worktree active --title <task_name> --command "<agent_command>" --json
ROAN terminal wait --terminal <handle> --for tui-idle --timeout-ms 60000 --json
ROAN orchestration dispatch --task <task_id> --to <handle> --inject
```

To give a Task to a terminal or chat ROAN IDE did not start:

```text
ROAN orchestration worker-start --task <task_id> --terminal <handle> --json
```
