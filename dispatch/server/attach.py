"""Attachment names and part sizes. Signing is shared with the worker archive."""
import re

from common.object_store import Creds, S3, StorageError, load_creds

PART_SIZE = 32 * 1024 * 1024
MAX_PARTS = 10000
MAX_IMAGES = 16  # reference images in one request


def safe_name(name: str) -> str:
    """The file's own name, made safe for a storage key and a download: no path, no control or odd chars."""
    base = re.split(r"[\\/]", name or "")[-1].strip()
    base = re.sub(r"[^\w.\- ()一-鿿]", "_", base).strip(" .")
    return (base or "file")[:120]


def parts_for(size: int) -> int:
    return 1 if size <= PART_SIZE else -(-size // PART_SIZE)
