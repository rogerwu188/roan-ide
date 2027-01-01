"""admin.html as this site sends it, and what it sends when a release brings a page whose marks do not pair up.

The parts of the main site are cut once for each file (app._admin_shell keeps the result). The page that came out is
kept beside the database: with a broken page the site goes on with that one, and its administrators are told once.
"""
import hashlib
import os
import threading
from pathlib import Path

from server import page_marks

SENDER = "admin-page"
META = "admin_page_fault"
_lock = threading.Lock()
_broken = {}       # where the page is kept: the file that was refused last. It is not read through at every visit


def site(mirror, self_managed):
    """None: the main site, which sends the page as it is."""
    return None if not mirror else page_marks.SELF if self_managed else page_marks.MIRROR


def load(s, raw, kind, prepared=None):
    """(the page, the sha256 of the file it was made from). MarkError when there is no page this site may send."""
    sha = hashlib.sha256(raw).hexdigest()
    path = getattr(s.db, "path", None)
    if path in (None, ":memory:"):       # no folder to keep a page in
        return (prepared if prepared is not None else _page(raw, kind)), sha
    place = Path(path).parent / f"admin-page-{kind or 'main'}.html"
    with _lock:
        try:
            if _broken.get(place, ("",))[0] == sha:
                raise page_marks.MarkError(_broken[place][1])
            text = prepared if prepared is not None else _page(raw, kind)
        except page_marks.MarkError as exc:
            fresh, _broken[place] = _broken.get(place, ("",))[0] != sha, (sha, str(exc))
            kept = _kept(place)
            if fresh:
                print(f"admin page error: {exc}; {'the last good page stays' if kept else 'no earlier page'}", flush=True)
            if not kept:
                raise page_marks.MarkError(str(exc)) from None
            _tell(s, sha)
            return kept
        _keep(place, sha, text)
        return text, sha


def _page(raw, kind):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise page_marks.MarkError(str(exc)) from None
    if kind:
        return page_marks.page(text, kind)
    page_marks.check(text)
    return text


def _kept(place):
    try:
        sha, _, text = place.read_text(encoding="utf-8").partition("\n")
    except (OSError, ValueError):
        return None
    return (text, sha) if text else None


def _keep(place, sha, text):
    try:
        with open(place, encoding="utf-8") as f:
            if f.readline().strip() == sha:
                return
    except (OSError, ValueError):
        pass
    fresh = place.with_name(place.name + ".new")
    try:
        with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8", newline="") as f:
            f.write(f"{sha}\n{text}")
            f.flush()
            os.fsync(f.fileno())
        os.replace(fresh, place)
    except OSError as exc:         # the page is served all the same
        print(f"admin page copy error: {type(exc).__name__}", flush=True)


def _tell(s, sha):
    try:
        with s.db.conn.transaction():
            if s.db.one("SELECT 1 FROM meta WHERE key=? AND value=?", META, sha):
                return
            s.db.run("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", META, sha)
            for m in s.db.all("SELECT instance_id FROM members WHERE project=? AND role='admin'", s.project()):
                tid = s.receipts.system_ticket(s.db, s.now(), s.project(), m["instance_id"], "管理页更新未生效",
                                               "新的管理页文件有误，当前继续使用上一版。请更新到修复后的版本。", SENDER)
                s.personal_inbox.address(s.get_task(tid), system=True, push=True)
    except Exception as exc:       # a notice must never keep the page from being served
        print(f"admin page notice error: {type(exc).__name__}", flush=True)
