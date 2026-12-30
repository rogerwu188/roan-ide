"""Verify a moved address without forwarding any session or bearer to an unverified host."""
import json
import os
import re
import secrets
import tempfile
import urllib.request
from pathlib import Path

from common import config, site_spec


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, fields=None):
    body = json.dumps(fields).encode() if fields else None
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=10) as reply:
        return json.loads(reply.read(2048))


def reconnect(old, response, path, worker=None):
    try:
        msg = response.json()
        dest = msg["moved"]
        if (not msg.get("public_key") or old == dest or
                not all(url.startswith("https://") and site_spec.DOMAIN.fullmatch(url[8:]) for url in (old, dest))):
            return
        key = "AGENT_RUNTIME_SERVER_URL"
        original = path.read_bytes()
        env = config.parse_env_file(path)
        if (path.is_symlink() or env.get(key, "").rstrip("/") != old or
                worker is not None and env.get("AGENT_RUNTIME_WORKER_NAME") != worker):
            return
        nonce = secrets.token_hex(16)
        proof = request(dest + "/v1/site-move/proof/" + nonce)["proof"]
        result = request(old + "/v1/site-move/verify", dict(nonce=nonce, proof=proof, moved=dest))
        if result.get("verified") != dest:
            return
        updated = re.sub(r"(?m)^[ \t]*AGENT_RUNTIME_SERVER_URL[ \t]*=.*$", key + "=" + dest,
                         original.decode())
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(updated.encode())
                out.flush()
                os.fsync(out.fileno())
                out.close()
                if path.read_bytes() != original:
                    return
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        return dest
    except (ValueError, TypeError, AttributeError, OSError, KeyError):
        return None
