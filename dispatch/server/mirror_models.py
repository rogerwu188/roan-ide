"""Model namespace for a standalone site."""
from fastapi import HTTPException, Request
from server import channel_budget


def managed_id(cid):
    return isinstance(cid, str) and cid.startswith("sm_")


def managed_source(source):
    return isinstance(source, str) and source.startswith("ch:sm_")


def current(db):
    return None


def document(db):
    return None


def rule(db, kind):
    return None


def is_mirror(db):
    return True


def local_guard(s):
    async def guard(request: Request):
        if managed_id(request.url.path.rstrip("/").rsplit("/", 1)[-1]):
            raise HTTPException(404)
    return guard


STATUS = {channel_budget.SPENT: "exhausted", channel_budget.DAILY: "daily", channel_budget.EXPIRED: "expired"}


