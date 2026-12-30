"""2026-12-22 (维护者): the ordering side (Claude, GPT, the IDE) keeps every record; the hub and the work machines are
not an archive. One number for every machine: what this side keeps locally is kept for DAYS days (default 3,
AGENT_RUNTIME_RETENTION_DAYS overrides), then deleted - task directories, idle repository caches, the worker's own
agent sessions, logs, evidence archives, unused test environments, the mailbox copies' history."""
import os

DEFAULT_DAYS = 3.0


def days() -> float:
    try:
        value = float(os.environ.get("AGENT_RUNTIME_RETENTION_DAYS") or DEFAULT_DAYS)
    except ValueError:
        return DEFAULT_DAYS
    return value if value > 0 else DEFAULT_DAYS


DAYS = days()
SECONDS = DAYS * 86400
FORCE_DAYS = max(7.0, DAYS)   # older workers' threshold, and how long outputs/ files the server refuses stay. Never authorizes deleting unsaved code.
