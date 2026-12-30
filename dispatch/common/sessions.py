import hashlib

SESSION_DIR_PREFIX = "s_"


def session_dir_name(session_key: str) -> str:
    """Work dir name shared by every step of one session: s_<sha256(session_key)[:16]>."""
    return SESSION_DIR_PREFIX + hashlib.sha256(session_key.encode()).hexdigest()[:16]
