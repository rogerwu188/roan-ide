"""The local installation, never an identity supplied by a web request."""
from dataclasses import dataclass
import re

from common import config
from server import mirror_storage

NAME = re.compile("[a-z0-9][a-z0-9-]{0,30}")
DEFAULTS = ("gpt", "claude", "gemini")


@dataclass(frozen=True)
class Site:
    name: str
    hostname: str
    instance: str


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate field")
    return result


def local_site(primary):
    if moved := mirror_storage.moved_site():
        return Site(moved["site"], moved["source"], moved["instance"])
    if config.self_managed():
        from server import site_link_client
        return site_link_client.local_site(primary)
