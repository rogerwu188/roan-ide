"""The terminal is a site-local channel, independent of task leases."""
FEATURE = "web_terminal_v1"
LIMIT = 3
GRACE = 60
IDLE = 30 * 60
WORKER = "/w/terminal/channel"
MAX_FRAME = 65536
MODES = ("shell", "claude_code", "codex")
