"""Wire constants shared by the scheduler and the two CLI adapters."""
import re

FEATURE = "dispatch_tools_v1"
CONTROLLER = "controller_tools_v1"
TOKEN_ENV = "AR_DISPATCH_TOKEN"
PREFIX = "ark_d_"
TOKEN = re.compile(r"ark_d_[A-Za-z0-9_-]{43}")
TOOLS = frozenset({
    "list_workers", "list_tasks", "get_task_status", "get_task_result", "list_events",
    "list_project_sessions", "list_merge_requests", "check_inbox", "ack_ticket", "done_ticket",
    "submit_task", "append_task", "update_inbox_branch",
})
