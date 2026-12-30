"""Give freed memory back to the system. glibc keeps what a burst of requests has used, in an arena per thread: on a
2 GB machine without swap that memory is missing for the other sites (2026-12-28)."""
import ctypes
import re

GROWN_MB = 32     # less is not worth the pause: other threads wait for the allocator meanwhile (tens of ms)
M_ARENA_MAX = -8  # malloc.h
kept = None       # MB in use after the last time


def _libc():
    try:
        libc = ctypes.CDLL(None)
        return libc if hasattr(libc, "malloc_trim") and hasattr(libc, "mallopt") else None
    except (OSError, TypeError):
        return None    # not glibc


def few_arenas():
    """Before threads start. The interpreter lets one thread allocate at a time, so many arenas gain nothing."""
    if libc := _libc():
        libc.mallopt(M_ARENA_MAX, 2)


def used():
    try:
        with open("/proc/self/status") as f:
            return int(re.search(r"^RssAnon:\s+(\d+) kB$", f.read(), re.M)[1]) >> 10
    except (OSError, TypeError):
        return None


def give_back():
    """Every minute, only after growth."""
    global kept
    now = used()
    if now is None or kept is not None and now < kept + GROWN_MB:
        if now is not None:
            kept = min(kept, now)
        return
    if libc := _libc():
        libc.malloc_trim(0)
        kept = used()
        if now - kept >= GROWN_MB:
            print(f"heap given back={now - kept}MB in use={kept}MB", flush=True)
