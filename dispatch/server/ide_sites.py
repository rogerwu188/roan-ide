"""Public IDE site identity and the mirror side of membership discovery."""
import hashlib
import hmac

from server import site_brand, site_link_wire as wire


def identity(host, brand, *, primary=False):
    logo = site_brand.logo_url(brand)
    return {"name": brand.name or (site_brand.OURS if primary else host),
            "logo_url": "https://" + host + logo if logo else None}


def digest(key, email):
    return hmac.digest(bytes.fromhex(key), email.strip().lower().encode(), "sha256").hex()


def revision(digests):
    return hashlib.sha256("".join(digests).encode("ascii")).hexdigest()


def sync(db, project):
    """A probe detects a restored primary too. Unchanged members need no upload."""
    from server import site_relay
    site = db.plan.site
    if not site or site.name == "main" or not site.instance:
        return
    state = site_relay.ide_members({"op": wire.IDE_MEMBERS})
    key = state["key"]
    if state["instance"] != site.instance or not wire.IDE_DIGEST.fullmatch(key):
        raise ValueError("wrong IDE directory")
    previous = state["revision"]

    def snapshot():
        rows = db.conn.execute("SELECT email FROM members WHERE project=?", (project,))
        hashes = sorted({digest(key, row[0]) for row in rows})
        return hashes, revision(hashes)

    hashes, current = db.fact(("ide-members", project, key), snapshot)
    if previous == current:
        return
    # Send an explicit empty snapshot when the last member leaves.
    for part, start in enumerate(range(0, max(1, len(hashes)), wire.IDE_PAGE)):
        end = start + wire.IDE_PAGE
        reply = site_relay.ide_members(dict(op=wire.IDE_MEMBERS, previous=previous, revision=current,
                                            part=part, more=end < len(hashes), digests=hashes[start:end]))
        if reply != {"accepted": part}:
            raise ValueError("IDE directory not acknowledged")
