"""Stored text the console reads again and again: the same JSON report or timestamp is parsed once.

Rows change rarely between two refreshes (an offline machine's never do), so most texts are the ones read last time."""
import json
from datetime import datetime, timezone
from functools import lru_cache

KEEP_CHARS = 32768   # a longer text is parsed each time: the cache stays small

_loads = lru_cache(maxsize=8192)(json.loads)


def shared(text):
    """json.loads, for a caller that only reads the result: other callers hold the same object. Never change it."""
    return _loads(text) if isinstance(text, str) and len(text) <= KEEP_CHARS else json.loads(text)


@lru_cache(maxsize=8192)
def _utc(text):
    if len(text) == 27 and text[10] == "T" and text[26] == "Z":
        try:
            return datetime.fromisoformat(text[:26]).replace(tzinfo=timezone.utc)   # what now() writes; 3.10 has no "Z"
        except ValueError:
            pass
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def utc(text):
    """The moment a stored "%Y-%m-%dT%H:%M:%S.%fZ" names. Like strptime: ValueError / TypeError for anything else."""
    if not isinstance(text, str):
        raise TypeError("a stored timestamp is text")
    return _utc(text)
