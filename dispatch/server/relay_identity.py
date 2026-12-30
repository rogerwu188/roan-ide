"""identity for the ROAN IDE relay (relay.example.com). Contract v1: ROAN-RELAY.md 调度中心待实现契约.

A member's IDE sign-in key (client_keys, client_type='agent') is traded for a 180-second ES256 token that the relay
verifies with the public JWKS and then checks here on every use (introspect). Off unless
AGENT_RUNTIME_RELAY_DIRECTOR_URL is set.

- sub / prof: members.instance_id (random, one per member row, never reused, holds no e-mail).
- Signing keys: P-256, generated here when first needed. The private half is sealed with key_vault (as the media
  provider keys are) and leaves the vault only inside _sign(). Rows are never deleted, so a kid is never reused.
- A revocation row is never changed: a restoration lifts it with a relay_lifted row, and the grants it ended stay
  ended. Unbinding a computer ends its grants, keeps a relay_unbindings record and frees it for any member.
- relay_grants holds each token's sha256 and jti, never the token. Removing a member, revoking or deleting the
  sign-in key needs no hook here: introspect joins the live members and client_keys rows.
"""
import base64
import hashlib
import ipaddress
import json
import math
import re
import secrets
import threading
import time
import uuid
from collections import deque

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature
from fastapi import Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from common import config
from server import key_vault

SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_keys(
  id INTEGER PRIMARY KEY AUTOINCREMENT, kid TEXT NOT NULL UNIQUE, x TEXT NOT NULL, y TEXT NOT NULL,
  key_alg TEXT NOT NULL, key_nonce BLOB, key_ct BLOB, created_at INTEGER NOT NULL,
  sign_from INTEGER NULL, revoked_at INTEGER NULL);
CREATE TABLE IF NOT EXISTS relay_hosts(
  host_id TEXT PRIMARY KEY, key_sha256 TEXT NOT NULL UNIQUE, sub TEXT NOT NULL, client_id TEXT NOT NULL,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS relay_hosts_sub ON relay_hosts(sub);
CREATE TABLE IF NOT EXISTS relay_grants(
  jti TEXT PRIMARY KEY, token_sha256 TEXT NOT NULL UNIQUE, sub TEXT NOT NULL, client_id TEXT NOT NULL,
  host_id TEXT NOT NULL, kid TEXT NOT NULL, issued_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  revoked_at INTEGER NULL);
CREATE INDEX IF NOT EXISTS relay_grants_expiry ON relay_grants(expires_at);
CREATE TABLE IF NOT EXISTS relay_issue_counts(minute INTEGER PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS relay_revocations(
  id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, scope TEXT NOT NULL, target TEXT NOT NULL,
  reason TEXT NOT NULL, actor TEXT NOT NULL, revoked_at_ms INTEGER NOT NULL, affected INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS relay_revocations_target ON relay_revocations(scope, target);
CREATE TABLE IF NOT EXISTS relay_restorations(
  id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, target TEXT NOT NULL, reason TEXT NOT NULL,
  actor TEXT NOT NULL, restored_at_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS relay_lifted(revocation_id TEXT PRIMARY KEY, restoration_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS relay_unbindings(
  id INTEGER PRIMARY KEY AUTOINCREMENT, host_id TEXT NOT NULL, key_sha256 TEXT NOT NULL, sub TEXT NOT NULL,
  client_id TEXT NOT NULL, actor TEXT NOT NULL, unbound_at_ms INTEGER NOT NULL, affected INTEGER NOT NULL);
"""
DIRECTOR_ENV = "AGENT_RUNTIME_RELAY_DIRECTOR_URL"
AUDIENCE, PURPOSE = "roan-relay", "host-control"
TOKEN_TTL = 180
MAX_TOKEN = 8192
MAX_BODY = 4096
GRANT_KEEP = 3600                  # after expiry
KEY_ROTATE = 90 * 86400            # a new key is published this long after the current one started signing
KEY_LEAD = 600                     # ... and starts signing this much later, so every relay has fetched it
KEY_LINGER = TOKEN_TTL + 120       # an old public key stays published this long after its last signature
VAULT_OWNER = "relay-signing"
# (per IP, per key) a minute. The relay checks every host from one address, so introspect's IP limit is wide.
LIMITS = {"context": (300, 60), "token": (120, 20), "refresh": (300, 30), "introspect": (1200, 60)}
WINDOW = 60

s = None   # server.app, set by mount()


class RelayError(Exception):
    def __init__(self, status: int, code: str, retry: int = 0):
        super().__init__(code)
        self.status, self.code = status, code
        self.retry = retry or (5 if status == 503 else 0)


def epoch() -> float:
    return time.time()


def director_url() -> str:
    return config.get(DIRECTOR_ENV).strip()


def issuer() -> str:
    """This site's own public address, from configuration only (never the Host header)."""
    try:
        return "https://" + s.trial_host()
    except HTTPException:
        raise RelayError(503, "UNAVAILABLE") from None


# ---- rate limits: one server process, so memory is enough

class Limiter:
    def __init__(self, window: int = WINDOW):
        self.hits, self.lock, self.window = {}, threading.Lock(), window

    def hit(self, key: tuple, limit: int) -> None:
        t = time.monotonic()
        with self.lock:
            if len(self.hits) > 20000:
                self.hits = {k: q for k, q in self.hits.items() if q[-1] > t - self.window}
            q = self.hits.setdefault(key, deque())
            while q and q[0] <= t - self.window:
                q.popleft()
            if len(q) >= limit:
                raise RelayError(429, "RATE_LIMITED", max(1, math.ceil(q[0] + self.window - t)))
            q.append(t)


limiter = Limiter()


def client_ip(request: Request) -> str:
    """As ide_audit: the server listens on loopback only, behind cloudflared, which sets CF-Connecting-IP."""
    peer = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address((request.headers.get("cf-connecting-ip") or "").strip())
    except ValueError:
        return peer
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else str(ip)


def limit_ip(route: str, request: Request) -> None:
    limiter.hit((route, "ip", client_ip(request)), LIMITS[route][0])


def limit_key(route: str, key: str) -> None:
    limiter.hit((route, "key", key), LIMITS[route][1])


# ---- requests

def bearer(request: Request) -> str:
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


async def read_body(request: Request) -> bytes:
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_BODY:
            raise RelayError(413, "BODY_TOO_LARGE")
    return data


def parse_body(raw: bytes, fields: tuple) -> list:
    """Exactly these string fields, in this order."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise RelayError(400, "INVALID_REQUEST") from None
    if not isinstance(body, dict) or set(body) != set(fields) or not all(isinstance(v, str) for v in body.values()):
        raise RelayError(400, "INVALID_REQUEST")
    return [body[f] for f in fields]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def host_key(relay_host_id: str, public_key: str) -> str:
    """The sha256 (hex) of a computer's public key, after checking the key and the host id it gives."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{16}", relay_host_id):
        raise RelayError(400, "INVALID_REQUEST")
    try:
        key = base64.b64decode(public_key, validate=True)
    except ValueError:
        raise RelayError(400, "INVALID_HOST_KEY") from None
    if len(key) != 32 or base64.b64encode(key).decode() != public_key:
        raise RelayError(400, "INVALID_HOST_KEY")
    digest = hashlib.sha256(key)
    if b64url(digest.digest())[:16] != relay_host_id:
        raise RelayError(403, "HOST_ID_MISMATCH")
    return digest.hexdigest()


# ---- who is calling

def login_key(token: str) -> dict:
    """The active IDE sign-in key behind a Bearer value. The admin key, worker tokens, shared or per-project
    connector keys and relay tokens are not one."""
    k = None
    if token.startswith(s.CLIENT_KEY_PREFIX) and len(token) <= 200:
        k = s.db.one("""SELECT id, owner_email, owner_member_id FROM client_keys WHERE key_hash=?
                        AND revoked_at IS NULL AND client_type='agent' AND owner_email IS NOT NULL""",
                     s.token_hash(token))
    if not k:
        raise RelayError(401, "INVALID_LOGIN")
    return k


def member_sub(k: dict, code: str) -> str:
    """The member this key was issued to, still a member (one added again under the same e-mail is another)."""
    sub = s.member_instance(k["owner_email"])
    if not sub or sub != k["owner_member_id"]:
        raise RelayError(403, code)
    return sub


STANDING = " AND NOT EXISTS (SELECT 1 FROM relay_lifted l WHERE l.revocation_id=r.id)"


def blocked(sub: str, client_id: str) -> bool:
    return bool(s.db.one("""SELECT 1 FROM relay_revocations r WHERE ((scope='member' AND target=?)
                            OR (scope='client_key' AND target=?))""" + STANDING, sub, client_id))


# ---- signing keys. Current: the one with the latest sign_from that has come. sign_from NULL: revoked before use.

def _vault_site() -> str:
    return "relay-signing:" + s.project()


def _new_key(sign_from: int, t: int) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_numbers()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    kid = "rk_" + secrets.token_hex(12)
    first = not s.db.one("SELECT 1 FROM relay_keys WHERE key_ct IS NOT NULL LIMIT 1")
    nonce, sealed = key_vault.encrypt(s.agent_key_db_path(), _vault_site(), VAULT_OWNER, kid, pem, create=first)
    s.db.run("""INSERT INTO relay_keys(kid,x,y,key_alg,key_nonce,key_ct,created_at,sign_from)
                VALUES(?,?,?,?,?,?,?,?)""", kid, b64url(pub.x.to_bytes(32, "big")), b64url(pub.y.to_bytes(32, "big")),
             key_vault.ALG, nonce, sealed, t, sign_from)


def _current(t: int):
    return s.db.one("SELECT * FROM relay_keys WHERE sign_from<=? ORDER BY sign_from DESC, id DESC LIMIT 1", t)


def signing_key(t: int) -> dict:
    """The key that signs now: made when there is none, replaced when revoked; its successor is published
    KEY_LEAD ahead. Raises KeyVaultUnavailable."""
    with s.db.conn.transaction():
        cur = _current(t)
        coming = s.db.one("SELECT id FROM relay_keys WHERE sign_from>? AND revoked_at IS NULL ORDER BY id LIMIT 1", t)
        if not cur or cur["revoked_at"]:
            if coming:
                s.db.run("UPDATE relay_keys SET sign_from=? WHERE id=?", t, coming["id"])
            else:
                _new_key(t, t)
            return _current(t)
        if not coming and t - cur["sign_from"] >= KEY_ROTATE:
            try:
                _new_key(t + KEY_LEAD, t)
            except key_vault.KeyVaultUnavailable as e:   # the current key still works
                print(f"relay key rotation failed: {e.reason}", flush=True)
        return cur


def published_keys(t: int) -> list:
    """The unrevoked keys a relay may need: the coming one, the current one, and older ones until their last
    token is over."""
    rows = s.db.all("SELECT * FROM relay_keys WHERE sign_from IS NOT NULL ORDER BY sign_from, id")
    return [k for k, after in zip(rows, rows[1:] + [None])
            if not k["revoked_at"] and (after is None or after["sign_from"] + KEY_LINGER > t)]


def _sign(k: dict, claims: dict) -> str:
    pem = key_vault.decrypt(s.agent_key_db_path(), _vault_site(), VAULT_OWNER, k["kid"], k["key_alg"],
                            k["key_nonce"], k["key_ct"])
    key = serialization.load_pem_private_key(pem.encode(), None)
    text = ".".join(b64url(json.dumps(part, separators=(",", ":")).encode())
                    for part in ({"alg": "ES256", "typ": "JWT", "kid": k["kid"]}, claims))
    r, v = decode_dss_signature(key.sign(text.encode(), ec.ECDSA(hashes.SHA256())))
    return text + "." + b64url(r.to_bytes(32, "big") + v.to_bytes(32, "big"))


def _verified(token: str, x: str, y: str) -> bool:
    try:
        text, _, sig = token.rpartition(".")
        raw = unb64url(sig)
        if len(raw) != 64:
            return False
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(unb64url(x), "big"), int.from_bytes(unb64url(y), "big"),
                                            ec.SECP256R1()).public_key()
        pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                   text.encode(), ec.ECDSA(hashes.SHA256()))
        return True
    except (InvalidSignature, ValueError):
        return False


def prune(t: int) -> None:
    s.db.run("DELETE FROM relay_grants WHERE expires_at<?", t - GRANT_KEEP)
    s.db.run("DELETE FROM relay_issue_counts WHERE minute<?", (t - 86400) // 60)
    keep = [k["kid"] for k in published_keys(t)]
    s.db.run(f"""UPDATE relay_keys SET key_nonce=NULL, key_ct=NULL WHERE key_ct IS NOT NULL
                 AND kid NOT IN ({','.join('?' * len(keep))})""", *keep)


# ---- operations

def op_context(token: str) -> dict:
    k = login_key(token)
    limit_key("context", k["id"])
    sub = member_sub(k, "MEMBER_DISABLED")
    url = director_url()
    return {"sub": sub, "prof": sub, "relayEntitled": bool(url) and not blocked(sub, k["id"]), "directorUrl": url}


def op_issue(route: str, token: str, raw: bytes) -> dict:
    limit_key(route, login_key(token)["id"])
    # One transaction with the checks: a removal or revocation is either seen here or sees this grant.
    with s.db.conn.transaction():
        k = login_key(token)
        if not director_url():
            raise RelayError(403, "RELAY_FORBIDDEN")
        sub = member_sub(k, "RELAY_FORBIDDEN")
        if blocked(sub, k["id"]):
            raise RelayError(403, "RELAY_FORBIDDEN")
        host_id, public_key = parse_body(raw, ("relayHostId", "hostPublicKeyB64"))
        digest = host_key(host_id, public_key)
        t = int(epoch())
        bound = s.db.one("SELECT * FROM relay_hosts WHERE host_id=? OR key_sha256=?", host_id, digest)
        if bound and (bound["sub"] != sub or bound["key_sha256"] != digest):
            raise RelayError(409, "HOST_BINDING_CONFLICT")
        if route == "refresh" and (not bound or bound["client_id"] != k["id"]):
            raise RelayError(409, "HOST_NOT_REGISTERED")
        if not bound:
            s.db.run("INSERT INTO relay_hosts VALUES(?,?,?,?,?,?)", host_id, digest, sub, k["id"], t, t)
        else:   # updated_at: its latest token; another key: the same member signed in again on this computer
            s.db.run("UPDATE relay_hosts SET client_id=?, updated_at=? WHERE host_id=?", k["id"], t, host_id)
        signer = signing_key(t)
        claims = {"iss": issuer(), "aud": AUDIENCE, "sub": sub, "prof": sub, "relayHostId": host_id,
                  "purpose": PURPOSE, "iat": t, "exp": t + TOKEN_TTL, "jti": str(uuid.uuid4())}
        jwt = _sign(signer, claims)
        s.db.run("""INSERT INTO relay_grants(jti,token_sha256,sub,client_id,host_id,kid,issued_at,expires_at)
                    VALUES(?,?,?,?,?,?,?,?)""", claims["jti"], s.token_hash(jwt), sub, k["id"], host_id,
                 signer["kid"], t, claims["exp"])
        s.db.run("INSERT INTO relay_issue_counts VALUES(?,1) ON CONFLICT(minute) DO UPDATE SET n=n+1", t // 60)
        prune(t)
    return {"relayToken": jwt, "expiresAt": claims["exp"] * 1000}


def op_jwks() -> dict:
    if not director_url():
        raise RelayError(503, "NO_SIGNING_KEY")
    t = int(epoch())
    try:
        signing_key(t)
    except key_vault.KeyVaultUnavailable:
        raise RelayError(503, "NO_SIGNING_KEY") from None
    return {"keys": [{"kty": "EC", "crv": "P-256", "alg": "ES256", "use": "sig", "kid": k["kid"], "x": k["x"],
                      "y": k["y"]} for k in published_keys(t)]}


def op_introspect(token: str) -> dict:
    limit_key("introspect", s.token_hash(token))
    if not director_url() or len(token) > MAX_TOKEN:
        return {"active": False}
    # One statement: the grant, its key, the sign-in key, the member and the computer as they are at one moment.
    g = s.db.one("""SELECT g.jti, sk.x, sk.y FROM relay_grants g
        JOIN relay_keys sk ON sk.kid=g.kid AND sk.revoked_at IS NULL
        JOIN client_keys c ON c.id=g.client_id AND c.revoked_at IS NULL AND c.client_type='agent'
                          AND c.owner_member_id=g.sub
        JOIN members m ON m.project=? AND m.email=c.owner_email AND m.instance_id=g.sub
        JOIN relay_hosts h ON h.host_id=g.host_id AND h.sub=g.sub
        WHERE g.token_sha256=? AND g.revoked_at IS NULL AND g.expires_at>?
          AND NOT EXISTS (SELECT 1 FROM relay_revocations r WHERE ((r.scope='member' AND r.target=g.sub)
                          OR (r.scope='client_key' AND r.target=g.client_id))""" + STANDING + ")",
                 s.project(), s.token_hash(token), int(epoch()))
    if not g or not _verified(token, g["x"], g["y"]):
        return {"active": False}
    return {"active": True, "jti": g["jti"]}


def web_session(request: Request) -> dict:
    """Who is signed in to /admin. A session only: these changes are recorded under a person."""
    user = s.session_user(request)
    if not user:
        raise RelayError(401, "LOGIN_REQUIRED")
    if request.headers.get("x-ar-session") != "1":
        raise RelayError(403, "CSRF_FAILED")
    return user


def admin_session(request: Request) -> str:
    user = web_session(request)
    if user["role"] != "admin":
        raise RelayError(403, "ADMIN_REQUIRED")
    return user["email"]


def idempotency_key(request: Request) -> str:
    try:
        return str(uuid.UUID(request.headers.get("idempotency-key") or ""))
    except ValueError:
        raise RelayError(400, "INVALID_REQUEST") from None


def target_reason(target: str, reason: str) -> str:
    reason = reason.strip()
    if not 1 <= len(target) <= 100 or not 1 <= len(reason) <= 256:
        raise RelayError(400, "INVALID_REQUEST")
    return reason


TARGETS = {   # scope: (is it there, the grants it ends)
    "member": ("SELECT 1 FROM members WHERE instance_id=? AND project=?", "sub"),
    "client_key": ("""SELECT 1 FROM client_keys k JOIN members m ON m.email=k.owner_email AND m.instance_id=k.owner_member_id
                      WHERE k.id=? AND k.client_type='agent' AND m.project=?""", "client_id"),
    "signing_key": ("SELECT 1 FROM relay_keys WHERE kid=? AND ? IS NOT NULL", "kid"),
}


def op_revoke(request: Request, raw: bytes) -> dict:
    admin_session(request)
    idem = idempotency_key(request)
    scope, target, reason = parse_body(raw, ("scope", "target", "reason"))
    reason = target_reason(target, reason)
    if scope not in TARGETS:
        raise RelayError(400, "INVALID_REQUEST")
    with s.db.conn.transaction():
        actor = admin_session(request)   # again under the lock: they may have been removed meanwhile
        row = s.db.one("SELECT * FROM relay_revocations WHERE idempotency_key=?", idem)
        if row and (row["scope"], row["target"], row["reason"]) != (scope, target, reason):
            raise RelayError(409, "IDEMPOTENCY_CONFLICT")
        if not row:
            exists, column = TARGETS[scope]
            if not s.db.one(exists, target, s.project()):
                raise RelayError(404, "TARGET_NOT_FOUND")
            ms = int(epoch() * 1000)
            t = ms // 1000
            n = s.db.run(f"UPDATE relay_grants SET revoked_at=? WHERE {column}=? AND revoked_at IS NULL AND expires_at>?",
                         t, target, t).rowcount
            if scope == "signing_key":
                s.db.run("""UPDATE relay_keys SET revoked_at=?, key_nonce=NULL, key_ct=NULL,
                            sign_from=CASE WHEN sign_from>? THEN NULL ELSE sign_from END
                            WHERE kid=? AND revoked_at IS NULL""", t, t, target)
            s.db.run("INSERT INTO relay_revocations VALUES(?,?,?,?,?,?,?,?)", "rr_" + uuid.uuid4().hex, idem, scope,
                     target, reason, actor, ms, n)
            row = s.db.one("SELECT * FROM relay_revocations WHERE idempotency_key=?", idem)
    if scope == "signing_key" and director_url():
        try:
            signing_key(int(epoch()))   # the replacement, at once; a failure must not undo the revocation
        except Exception as e:
            print(f"relay signing key replacement failed: {type(e).__name__}", flush=True)
    return {"revocationId": row["id"], "scope": scope, "target": target, "revokedAt": row["revoked_at_ms"],
            "affectedGrants": row["affected"]}


def require_enabled() -> None:
    if not director_url():
        raise RelayError(403, "RELAY_FORBIDDEN")


def op_restore(request: Request, raw: bytes) -> dict:
    """Lift every standing revocation of a member. New tokens only: the ended grants keep their revoked_at."""
    admin_session(request)
    require_enabled()
    idem = idempotency_key(request)
    target, reason = parse_body(raw, ("target", "reason"))
    reason = target_reason(target, reason)
    with s.db.conn.transaction():
        actor = admin_session(request)
        row = s.db.one("SELECT * FROM relay_restorations WHERE idempotency_key=?", idem)
        if row and (row["target"], row["reason"]) != (target, reason):
            raise RelayError(409, "IDEMPOTENCY_CONFLICT")
        if not row:
            if not s.db.one(TARGETS["member"][0], target, s.project()):
                raise RelayError(404, "TARGET_NOT_FOUND")
            rid = "rs_" + uuid.uuid4().hex
            if not s.db.run("""INSERT INTO relay_lifted SELECT r.id, ? FROM relay_revocations r
                               WHERE r.scope='member' AND r.target=?""" + STANDING, rid, target).rowcount:
                raise RelayError(409, "NOT_REVOKED")
            s.db.run("INSERT INTO relay_restorations VALUES(?,?,?,?,?,?)", rid, idem, target, reason, actor,
                     int(epoch() * 1000))
            row = s.db.one("SELECT * FROM relay_restorations WHERE id=?", rid)
    return {"restorationId": row["id"], "target": target, "restoredAt": row["restored_at_ms"]}


def op_unbind(request: Request, host_id: str) -> dict:
    """An administrator frees any computer, a member one of their own (another's looks like no computer at all)."""
    web_session(request)
    require_enabled()
    with s.db.conn.transaction():
        user = web_session(request)
        h = s.db.one("SELECT * FROM relay_hosts WHERE host_id=?", host_id)
        if not h or (user["role"] != "admin" and h["sub"] != s.member_instance(user["email"])):
            raise RelayError(404, "HOST_NOT_FOUND")
        ms = int(epoch() * 1000)
        n = s.db.run("UPDATE relay_grants SET revoked_at=? WHERE host_id=? AND revoked_at IS NULL AND expires_at>?",
                     ms // 1000, host_id, ms // 1000).rowcount
        s.db.run("DELETE FROM relay_hosts WHERE host_id=?", host_id)
        s.db.run("""INSERT INTO relay_unbindings(host_id,key_sha256,sub,client_id,actor,unbound_at_ms,affected)
                    VALUES(?,?,?,?,?,?,?)""", host_id, h["key_sha256"], h["sub"], h["client_id"], user["email"], ms, n)
    return {"relayHostId": host_id, "unboundAt": ms, "affectedGrants": n}


# ---- /admin, read only

def op_hosts(user: dict) -> dict:
    """The registered computers: all for an administrator, their own for a signed-in member. member is null when
    the one who registered it has been removed."""
    admin = user["role"] == "admin"
    if not admin and user.get("via") != "session":
        raise HTTPException(403, {"error_code": "SESSION_REQUIRED"})
    if not director_url():
        return {"enabled": False, "hosts": []}
    rows = s.db.all("""SELECT h.host_id, h.created_at, h.updated_at, c.client_label, m.email, m.name FROM relay_hosts h
                       LEFT JOIN members m ON m.instance_id=h.sub AND m.project=?
                       LEFT JOIN client_keys c ON c.id=h.client_id""" + ("" if admin else " WHERE h.sub=?")
                    + " ORDER BY h.updated_at DESC, h.host_id",
                    s.project(), *([] if admin else [s.member_instance(user["email"])]))
    return {"enabled": True, "hosts": [
        {"relayHostId": h["host_id"], "registeredAt": h["created_at"] * 1000, "lastIssuedAt": h["updated_at"] * 1000,
         "login": h["client_label"],
         "member": {"email": h["email"], "name": h["name"] or h["email"].split("@")[0]} if h["email"] else None}
        for h in rows]}


def op_overview() -> dict:
    t = int(epoch())
    cur = _current(t)
    return {"enabled": bool(director_url()), "kid": cur["kid"] if cur and not cur["revoked_at"] else None,
            "issued_24h": s.db.one("SELECT COALESCE(SUM(n),0) n FROM relay_issue_counts WHERE minute>?",
                                   (t - 86400) // 60)["n"],
            "hosts": s.db.one("SELECT COUNT(*) n FROM relay_hosts")["n"]}


def op_member(email: str) -> dict:
    sub = s.member_instance(s.norm_email(email))
    if not sub:
        raise HTTPException(404, {"error_code": "NOT_FOUND"})
    row = s.db.one("""SELECT reason, actor, revoked_at_ms FROM relay_revocations r WHERE scope='member' AND target=?"""
                   + STANDING + " ORDER BY revoked_at_ms DESC LIMIT 1", sub)
    return {"sub": sub, "hosts": s.db.one("SELECT COUNT(*) n FROM relay_hosts WHERE sub=?", sub)["n"],
            "revoked": bool(row),
            "revocation": {"reason": row["reason"], "actor": row["actor"], "revokedAt": row["revoked_at_ms"]}
            if row else None}


# ---- routes

NO_STORE = {"Cache-Control": "no-store"}


async def answer(work, unavailable: str = "UNAVAILABLE", headers: dict = NO_STORE) -> JSONResponse:
    """work() as JSON. Any failure is only a code and a request id; nothing sent by the caller is repeated or logged."""
    try:
        return JSONResponse(await work(), headers=headers)
    except RelayError as e:
        err = e
    except Exception as e:
        print(f"relay identity error: {type(e).__name__}", flush=True)
        err = RelayError(503, unavailable)
    return JSONResponse({"detail": {"error_code": err.code, "request_id": uuid.uuid4().hex}}, status_code=err.status,
                        headers=NO_STORE | ({"Retry-After": str(err.retry)} if err.retry else {}))


def mount(scheduler) -> None:
    global s
    s = scheduler
    app = s.app

    @app.get("/v1/relay/context")
    async def relay_context(request: Request):
        async def work():
            limit_ip("context", request)
            return await run_in_threadpool(op_context, bearer(request))
        return await answer(work)

    def issue(route: str, request: Request):
        async def work():
            limit_ip(route, request)
            return await run_in_threadpool(op_issue, route, bearer(request), await read_body(request))
        return answer(work)

    @app.post("/v1/relay/token")
    async def relay_token(request: Request):
        return await issue("token", request)

    @app.post("/v1/relay/refresh")
    async def relay_refresh(request: Request):
        return await issue("refresh", request)

    @app.get("/.well-known/roan-relay-jwks.json")
    async def relay_jwks():
        async def work():
            return await run_in_threadpool(op_jwks)
        return await answer(work, headers={"Cache-Control": "public, max-age=60"})

    @app.post("/v1/relay/introspect")
    async def relay_introspect(request: Request):
        async def work():
            limit_ip("introspect", request)
            await read_body(request)
            token = bearer(request)
            if not token:
                raise RelayError(401, "MISSING_BEARER")
            return await run_in_threadpool(op_introspect, token)
        return await answer(work, "STATUS_UNAVAILABLE")

    @app.post("/v1/admin/relay/revocations")
    async def relay_revoke(request: Request):
        async def work():
            return await run_in_threadpool(op_revoke, request, await read_body(request))
        return await answer(work)

    @app.post("/v1/admin/relay/restorations")
    async def relay_restore(request: Request):
        async def work():
            return await run_in_threadpool(op_restore, request, await read_body(request))
        return await answer(work)

    @app.delete("/v1/relay/hosts/{host_id}")
    async def relay_unbind(host_id: str, request: Request):
        async def work():
            return await run_in_threadpool(op_unbind, request, host_id)
        return await answer(work)

    @app.get("/v1/relay/hosts")
    def relay_hosts(user: dict = Depends(s.api_auth)):
        return JSONResponse(op_hosts(user), headers=NO_STORE)

    @app.get("/v1/admin/relay/overview", dependencies=[Depends(s.admin_auth)])
    def relay_overview():
        return JSONResponse(op_overview(), headers=NO_STORE)

    @app.get("/v1/admin/relay/members/{email}", dependencies=[Depends(s.admin_auth)])
    def relay_member(email: str):
        return JSONResponse(op_member(email), headers=NO_STORE)
