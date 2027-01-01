"""Generate user data at the enrolling site. cloud-init caches user data, so carry only a sealed ticket."""
import base64
import re
from pathlib import Path

from server import install_pkg, key_vault


def cloud_startup_script(site, ticket, name):
    if not re.fullmatch(r"[a-z0-9.-]+", site):
        raise ValueError("invalid host")
    return install_pkg.cloud_setup_script("https://" + site, ticket=ticket, worker_name=name)


def seal(s, code):
    nonce, ct = key_vault.encrypt(s.agent_key_db_path(), "cloud-startup:" + s.agent_key_site(), "cloud", "startup", code,
                                  create=not s.db.one("SELECT 1 FROM cloud_local WHERE digest IS NOT NULL"))
    return base64.urlsafe_b64encode(nonce + ct).decode()


def unseal(s, ticket):
    raw = base64.b64decode(ticket, altchars=b"-_", validate=True)
    return key_vault.decrypt(s.agent_key_db_path(), "cloud-startup:" + s.agent_key_site(), "cloud", "startup",
                             key_vault.ALG, raw[:12], raw[12:])


def customer_script(hostname):
    """Prepare a standalone rental without granting access to the primary pool."""
    if not re.fullmatch(r"[a-z0-9.-]+", hostname):
        raise ValueError("invalid host")
    template = Path(__file__).resolve().parent / "static/cloud-setup.sh"
    setup, marker, _ = template.read_text(encoding="utf-8").partition("# Managed instances already")
    if not marker or "@ENROLL_SOURCE@" in setup:
        raise ValueError("missing standalone setup")
    return setup.replace("@SERVER@", "https://" + hostname) + """
as_user bash -euo pipefail -c '
    curl -fsS --retry 5 "$1/install/worker.sh" -o "$HOME/roan-terminal.sh"
    chmod 700 "$HOME/roan-terminal.sh"
' -- "$server"
"""
