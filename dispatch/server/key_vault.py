"""encrypted recovery copies of 个人接入密钥.

Authentication still uses only client_keys.key_hash.  For a key made or reset by the signed-in owner the server
also keeps an encrypted copy (AES-256-GCM from the cryptography library, random nonce, random per-site key) in
agent_key_secrets, so the owner can view and copy it again after signing in from a new session.  Nothing here is
plaintext on disk, logged or derived from an existing credential.

The per-site protection material is one random 32-byte key in a 0600 file under a 0700 directory beside the
database, named after the site (public host + project).  It is created only when a new key is first generated or
reset, never at startup, while browsing, or when an old value is read; reading never creates or replaces it.  A
missing or damaged file, loose permissions, an unavailable library or a ciphertext that does not authenticate is
a safe, secret-free KeyVaultUnavailable error.  Ciphertexts are bound with AAD to site, owner e-mail and the
client_keys record id, so they cannot be moved between sites, people or records.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import stat
from pathlib import Path

ALG = "AESGCM-256"
_MAGIC = b"example-change\n"
_KEY_BYTES = 32
_NONCE_BYTES = 12
_FILE_BYTES = len(_MAGIC) + _KEY_BYTES
_DIRNAME = "agent-key-vault"


class KeyVaultUnavailable(Exception):
    """A safe, secret-free failure (missing/corrupt/unsafe material, unavailable AEAD, bad ciphertext)."""

    def __init__(self, reason: str = "unavailable"):
        super().__init__(reason)
        self.reason = reason


def _aad(site: str, owner: str, client_id: str) -> bytes:
    """Bind the ciphertext to the site, the owner and the client_keys row."""
    parts = (b"roan-agent-key-v1", site.encode("utf-8"), owner.encode("utf-8"), client_id.encode("utf-8"))
    out = bytearray()
    for part in parts:
        out += len(part).to_bytes(4, "big") + part
    return bytes(out)


def material_path(db_path: str, site: str) -> Path:
    """The site's own material file, beside (never inside) the database and outside the code tree."""
    tag = hashlib.sha256(site.encode("utf-8")).hexdigest()[:24]
    return Path(db_path).expanduser().resolve().parent / _DIRNAME / ("site-" + tag + ".key")


def _check_dir(path: Path) -> None:
    try:
        st = os.lstat(path)
    except OSError:
        raise KeyVaultUnavailable("material_dir") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o077):
        raise KeyVaultUnavailable("material_dir_permissions")


def _read_exact(fd: int, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        piece = os.read(fd, size - len(chunks))
        if not piece:
            break
        chunks += piece
    return bytes(chunks)


def _read_material(path: Path) -> bytes:
    """Read and check the material; never creates, replaces or repairs it."""
    _check_dir(path.parent)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise KeyVaultUnavailable("material_missing") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o077):
            raise KeyVaultUnavailable("material_permissions")
        if st.st_size != _FILE_BYTES:
            raise KeyVaultUnavailable("material_corrupt")
        data = _read_exact(fd, _FILE_BYTES + 1)
    except OSError:
        raise KeyVaultUnavailable("material_unreadable") from None
    finally:
        os.close(fd)
    if len(data) != _FILE_BYTES or not data.startswith(_MAGIC):
        raise KeyVaultUnavailable("material_corrupt")
    return data[len(_MAGIC):]


def _create_material(path: Path) -> bytes:
    """Create this site's material once, exclusively and with strict permissions; never overwrite."""
    parent = path.parent
    if not os.path.lexists(parent):
        try:
            os.mkdir(parent, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise KeyVaultUnavailable("material_unwritable") from None
    _check_dir(parent)
    key = secrets.token_bytes(_KEY_BYTES)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_material(path)   # another first generation won the race
    except OSError:
        raise KeyVaultUnavailable("material_unwritable") from None
    try:
        data = _MAGIC + key
        offset = 0
        while offset < len(data):
            offset += os.write(fd, data[offset:])
        os.fsync(fd)
        os.fchmod(fd, 0o600)
    except OSError:
        raise KeyVaultUnavailable("material_unwritable") from None
    finally:
        os.close(fd)
    return key


def _load_or_create(path: Path, create: bool) -> bytes:
    if os.path.lexists(path):
        return _read_material(path)
    if not create:
        raise KeyVaultUnavailable("material_missing")
    return _create_material(path)


def _aead():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception:
        raise KeyVaultUnavailable("library_unavailable") from None
    return AESGCM


def encrypt(db_path: str, site: str, owner: str, client_id: str, plaintext: str, create: bool = True) -> tuple[bytes, bytes]:
    """(nonce, ciphertext) for one key. `create` is true only for a real first generation/reset; a read path or a
    site that already has encrypted rows must pass False so a missing material is an error, never recreated."""
    if not site or not owner or not client_id or not plaintext:
        raise KeyVaultUnavailable("input")
    AESGCM = _aead()
    key = _load_or_create(material_path(db_path, site), create)
    nonce = os.urandom(_NONCE_BYTES)
    try:
        ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), _aad(site, owner, client_id))
    except Exception:
        raise KeyVaultUnavailable("encrypt_failed") from None
    return nonce, ct


def decrypt(db_path: str, site: str, owner: str, client_id: str, alg: str, nonce: bytes, ciphertext: bytes) -> str:
    if alg != ALG or not isinstance(nonce, (bytes, bytearray, memoryview)) or len(nonce) != _NONCE_BYTES \
            or not isinstance(ciphertext, (bytes, bytearray, memoryview)) or not ciphertext:
        raise KeyVaultUnavailable("ciphertext_invalid")
    AESGCM = _aead()
    key = _read_material(material_path(db_path, site))
    try:
        plain = AESGCM(key).decrypt(bytes(nonce), bytes(ciphertext), _aad(site, owner, client_id))
        return plain.decode("utf-8")
    except Exception:
        raise KeyVaultUnavailable("decrypt_failed") from None
