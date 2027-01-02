"""Attachment names and part sizes. Signing is shared with the worker archive."""
import re

from common.object_store import Creds, S3, StorageError, load_creds

PART_SIZE = 32 * 1024 * 1024
MIN_PART_SIZE = 8 * 1024 * 1024  # the smallest part a client may choose; PART_SIZE is the largest
MAX_PARTS = 10000
MAX_IMAGES = 16  # reference images in one request


def safe_name(name: str) -> str:
    """The file's own name, made safe for a storage key and a download: no path, no control or odd chars."""
    base = re.split(r"[\\/]", name or "")[-1].strip()
    base = re.sub(r"[^\w.\- ()一-鿿]", "_", base).strip(" .")
    return (base or "file")[:120]


def part_size(row: dict) -> int:
    """The part size this upload began with. Nothing recorded (older rows too): PART_SIZE."""
    return row.get("part_size") or PART_SIZE


def parts_for(size: int, step: int | None = None) -> int:
    return max(1, -(-size // (step or PART_SIZE)))
