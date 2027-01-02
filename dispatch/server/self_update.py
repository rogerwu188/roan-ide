"""Only registered in self mode. No URL, command, file name or package data from the browser."""
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException

import httpx

from common import config
from server import releases

BASE = Path("/var/lib/roan-self")
PATH = "/v1/settings/self-update"


def github_version():
    # The desktop client and scheduler have different version numbers in the public repository.
    repository = urlsplit("https://github.com/example/roan-ide").path
    url = f"https://raw.githubusercontent.com{repository}/main/dispatch/VERSION"
    with httpx.stream("GET", url, trust_env=False, follow_redirects=False, timeout=8) as response:
        response.raise_for_status()
        raw = bytearray()
        for block in response.iter_bytes():
            raw.extend(block)
            if len(raw) > 64:
                raise ValueError("version too long")
    version = releases.clean(raw.decode("ascii").strip())
    if not version:
        raise ValueError("invalid version")
    return version


def router(admin_auth, installed=None):
    api = APIRouter(dependencies=[Depends(admin_auth)])

    @api.post(PATH + "/check")
    def check():
        if not config.standalone():
            raise HTTPException(404)
        try:
            latest = github_version()
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, {"error_code": "UPDATE_CHECK_FAILED"}) from None
        current = releases.clean(installed()) if installed else None
        available = current and tuple(map(int, latest.split("."))) > tuple(map(int, current.split(".")))
        return dict(latest=latest, current=current, available=available)

    @api.get(PATH)
    def current():
        if config.standalone():
            return dict(state="current", current=releases.display(installed() if installed else None))
        try:
            info = json.loads((BASE / "status.json").read_text())
        except (OSError, ValueError):
            info = {"state": "failed"}
        if not isinstance(info, dict) or "state" not in info:
            info = {"state": "failed"}
        value = installed() if installed else None
        info["current"] = releases.display(value or info.get("current"))
        if info.get("latest") or info["state"] in ("available", "rollback"):
            if not releases.clean(info.get("latest")):
                info.update(state="failed", latest=releases.display(None))
        if (BASE / "requests/upgrade").exists():
            info["state"] = "upgrading"
        return info

    @api.post(PATH, status_code=202)
    def upgrade(version: str):
        info = current()
        if info["state"] not in ("available", "rollback") or not releases.clean(version) or info["latest"] != version:
            raise HTTPException(409)
        with tempfile.NamedTemporaryFile(dir=BASE / "requests") as request:
            request.write(version.encode("ascii"))
            request.flush()
            try:
                os.link(request.name, BASE / "requests/upgrade")
            except FileExistsError:
                raise HTTPException(409) from None
        return {"state": "upgrading"}

    return api


def panel(html, root):
    js = (root / "server/static/self-update.js").read_text()
    html = html.replace('id="releaseText">版本号待分配<', 'id="releaseText">未知版本<')  # i18n-skip
    return (html.replace("/*__OWN_TERMINAL_JS__*/", js + "\n/*__OWN_TERMINAL_JS__*/")
            .replace("/*__OWN_TERMINAL_REFRESH__*/", "selfUpdate.poll(enter);/*__OWN_TERMINAL_REFRESH__*/")
            .replace("/*__OWN_TERMINAL_CLEAR__*/", "selfUpdate.clear();/*__OWN_TERMINAL_CLEAR__*/"))
