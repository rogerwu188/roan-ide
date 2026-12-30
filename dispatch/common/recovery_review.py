"""Opaque task entries in the existing cleanup confirmation list. Never filesystem paths."""
import hashlib
import re

PREFIX = "/.task-recovery/"
ENTRY = re.compile(re.escape(PREFIX) + r"([0-9a-f]{16})/(t_[0-9a-f]{16})/([0-9a-f]{64})")
KIND = "任务暂存"
LIMIT = 65536
FILES, NAME = 20, 300      # files listed by name per task, and the longest name sent


def station(worker_id):
    return hashlib.sha256(worker_id.encode()).hexdigest()[:16]
