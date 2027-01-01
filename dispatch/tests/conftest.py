import atexit
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import pytest

import node_tool
import nosync

# Before anything below changes the environment: what pytest is started again with (None: it goes on as it is).
_NOSYNC = nosync.plan(dict(os.environ), getattr(sys, "orig_argv", []), getattr(sys.modules.get("__main__"), "__file__", None))

# Production isolation, applied before any test module imports common.config / worker.main.
# Test machines are often worker machines: inherited AGENT_RUNTIME_* settings, the real env file
# (loaded into os.environ by worker.main at import) or the real ~/agent-runtime-work (where a
# worker falls back when its configured work root is missing or not writable) would let a test
# Worker share the live worker's process state and SIGTERM its agents during startup cleanup.
_REAL_HOME = Path.home().resolve()
for _key in [k for k in os.environ if k.startswith("AGENT_RUNTIME_")]:
    del os.environ[_key]
# The tests describe one example deployment (common/deployment.py ships neutral defaults).
os.environ.update({
    'AGENT_RUNTIME_PRIMARY_HOST': 'agents.roan.example.com',
    'AGENT_RUNTIME_DEFAULT_TRIAL_HOST': 'samplesite.roan.example.com',
    'AGENT_RUNTIME_IDE_HOST': 'ide.roan.example.com',
    'AGENT_RUNTIME_SITE_DOMAIN': 'roan.example.com',
    'AGENT_RUNTIME_DEFAULT_S3_ENDPOINT': 'https://s3.example.com',
    'AGENT_RUNTIME_DEFAULT_S3_BUCKET': 'example-bucket',
    'AGENT_RUNTIME_DEFAULT_S3_CREDS': '.config/agent-runtime/s3.env',
    'AGENT_RUNTIME_DEFAULT_MAIL_FROM': 'no-reply@roan.example.com',
    'AGENT_RUNTIME_IDE_RELEASE_BASE': 'https://s3.example.com/example-bucket/sampleproject/downloads/roan-ide',
    'AGENT_RUNTIME_IDE_GITHUB_DOWNLOAD': 'https://github.com/example/roan/releases/download',
    'AGENT_RUNTIME_LEGACY_REPOS': 'example/roan',
    'AGENT_RUNTIME_STATION_REPO': 'example/roan',
    'AGENT_RUNTIME_SEED_BASE_REF': 'release',
    'AGENT_RUNTIME_LEGACY_PROJECT_LABEL': 'Example Project',
    'AGENT_RUNTIME_LEGACY_SUBMITTER': 'Maintainer',
    'AGENT_RUNTIME_SHARED_MACHINES': '0=laptop.example.org,1=station.example.org',
    'AGENT_RUNTIME_CLEAN_KEEP_TASKS': 'sample_task',
    'AGENT_RUNTIME_NO_CODE_FAILOVER': '0',
    'AGENT_RUNTIME_REQUIRE_BUILD_SAMPLE': '2',
    'AGENT_RUNTIME_STATION_NUMBERS': '0,1,2,3,4',
    'AGENT_RUNTIME_OPERATIONS_INBOX': 'Operations',
    'AGENT_RUNTIME_SUPERVISOR_INBOX': 'Coordinator',
    'AGENT_RUNTIME_TASK_PROTOCOL': 'team-task',
    'AGENT_RUNTIME_VENDOR_NAME': 'worker',
    'AGENT_RUNTIME_VENDOR_URL': 'https://vendor.example.com/zh-CN',
    'AGENT_RUNTIME_DEFAULT_RENT_URL': 'https://vendor.example.com/zh-CN/rentals/new',
    'AGENT_RUNTIME_DEFAULT_BUY_URL': 'https://vendor.example.com/zh-CN/pricing?plan=hardware',
    'AGENT_RUNTIME_DEFAULT_CENTER_URL': 'https://vendor.example.com/zh-CN/compute-centers',
    'AGENT_RUNTIME_DEFAULT_SIGNUP_URL': 'https://vendor.example.com/zh-CN/compute-centers#contact',
    'AGENT_RUNTIME_SITE_MODE': 'hosted',
})
_ISOLATED = Path(tempfile.mkdtemp(prefix="ar-tests-")).resolve()
atexit.register(shutil.rmtree, _ISOLATED, True)
# Before HOME changes: a launcher on the PATH may need the real one. "" or why the tests have no node.
from scripts.i18n_extract import packaged_node  # noqa: E402
_NO_NODE = "" if _NOSYNC else node_tool.install(_ISOLATED / "node-bin", packaged_node())
ISOLATED_HOME = _ISOLATED / "home"
ISOLATED_HOME.mkdir()
os.environ["HOME"] = str(ISOLATED_HOME)
os.environ["AGENT_RUNTIME_ENV_FILE"] = str(ISOLATED_HOME / "missing.env")
# Tests and their child workers must never prewarm production mirrors or fetch models.
os.environ["AGENT_RUNTIME_REPOS"] = ""
os.environ["AGENT_RUNTIME_FETCH_MODELS"] = "0"
# Nor install anything: a test worker's self-check would otherwise run apt-get where sudo needs no password
# (bubblewrap / socat, worker/isolation.py). The installer's own tests call it with fake programs.
os.environ["AGENT_RUNTIME_PROVISION"] = "0"
# A cleanup rests while the disk of this host is busy (worker/pace.py): not in tests that do not ask for it.
os.environ["AGENT_RUNTIME_CLEAN_PAUSE_MAX_SECONDS"] = "0"
_XDG = {"XDG_CONFIG_HOME": ".config", "XDG_CACHE_HOME": ".cache",
        "XDG_DATA_HOME": ".local/share", "XDG_STATE_HOME": ".local/state"}
for _key, _subdir in _XDG.items():
    os.environ[_key] = str(ISOLATED_HOME / _subdir)

NOT_RUN_REASON = f"{node_tool.NOT_RUN}没有运行：{_NO_NODE}"


def _verify_isolation():
    from common import config
    if not (Path.home().resolve() == config.HOME.resolve() == ISOLATED_HOME != _REAL_HOME
            and config.ENV_FILE.resolve() == ISOLATED_HOME / "missing.env"
            and not config.ENV_FILE.exists()
            and Path(config.DEFAULTS["AGENT_RUNTIME_WORK_ROOT"]).resolve().is_relative_to(ISOLATED_HOME)
            and all(Path(os.environ[key]).resolve() == ISOLATED_HOME / sub for key, sub in _XDG.items())):
        raise pytest.UsageError("Refusing to run tests without an isolated HOME, env file and work root")


# Some tests start workers at import time. A session fixture alone would be too late.
_verify_isolation()


@pytest.fixture(autouse=True, scope="session")
def isolated_home():
    _verify_isolation()
    yield ISOLATED_HOME
    shutil.rmtree(_ISOLATED, ignore_errors=True)


@pytest.fixture(scope="session")
def small_sqlite(isolated_home):
    """Use 1 KiB pages for test databases with hundreds of mostly empty tables and indexes."""
    path = _ISOLATED / "blank.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("PRAGMA page_size=1024; VACUUM;")
    return path.read_bytes()


@pytest.fixture(scope="session")
def server_db_bytes(small_sqlite):
    """Share immutable bytes only. Each writable database needs its own inode and WAL."""
    from server import app
    with tempfile.TemporaryDirectory(dir=_ISOLATED) as directory:
        path = Path(directory) / "empty.db"
        path.write_bytes(small_sqlite)
        db = app.DB(str(path))
        try:
            db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.conn.close()
        return path.read_bytes()


@pytest.fixture(autouse=True)
def no_leaked_public_host(monkeypatch):
    """Each test starts with no public host (the main site's default), as the isolation above intends. Some
    script-style checks set AGENT_RUNTIME_PUBLIC_HOST in os.environ when imported (test_3c_mcp_host.py), which
    would otherwise turn every later test into a mirror site. A test sets its own with monkeypatch."""
    monkeypatch.delenv("AGENT_RUNTIME_PUBLIC_HOST", raising=False)


@pytest.fixture(autouse=True)
def strict_cleanup(monkeypatch, request):
    """The rescue/credential checks are off in production during the test phase (worker/cleanup.py STRICT).
    Their own tests keep checking them; a test marked plain_cleanup sees the production default."""
    if request.node.get_closest_marker("plain_cleanup"):
        yield
        return
    try:
        from worker import cleanup
    except Exception:
        yield
        return
    monkeypatch.setattr(cleanup, "STRICT", True)
    yield


def pytest_configure(config):
    if _NOSYNC:
        nosync.restart(config, _NOSYNC, lambda: shutil.rmtree(_ISOLATED, True))
    config.addinivalue_line("markers", "plain_cleanup: run with the test-phase plain task-directory removal")
    config.addinivalue_line("markers", "shared_pages: console reads share results for a few seconds, as on a site")
    config.addinivalue_line("markers", "page_words: translation and wording checks; without node they are reported as not run")


def pytest_collection_modifyitems(items):
    if _NO_NODE:
        for item in items:
            if item.get_closest_marker("page_words"):
                item.add_marker(pytest.mark.skip(reason=NOT_RUN_REASON))


def pytest_terminal_summary(terminalreporter):
    """Its own line, so that a merge says these checks did not run instead of counting them as failed."""
    count = sum(NOT_RUN_REASON in str(r.longrepr) for r in terminalreporter.stats.get("skipped", ()))
    if count:
        terminalreporter.write_line(node_tool.not_run(count, _NO_NODE))


@pytest.fixture(autouse=True)
def isolated_scratch_roots(monkeypatch):
    """A worker sweep must never visit host temporary trees in tests."""
    monkeypatch.setenv("AGENT_RUNTIME_UPLOAD_LANES_DIR", str(_ISOLATED / "upload-lanes"))
    from worker import deep_cleanup
    monkeypatch.setattr(deep_cleanup, "TMP_ROOT", _ISOLATED / "tmp")
    monkeypatch.setattr(deep_cleanup, "SHM_ROOT", _ISOLATED / "shm")
    # the system temp sweep and a task's short temp directory stay inside the isolated tree too
    from worker import tmp_expire
    fallback = _ISOLATED / "fallback-tmp"
    fallback.mkdir(exist_ok=True)
    monkeypatch.setattr(tmp_expire, "FALLBACK_BASE", str(fallback))
    monkeypatch.setattr(tmp_expire, "bases", lambda mac=tmp_expire.MAC: [])


@pytest.fixture(autouse=True)
def fresh_pages(monkeypatch, request):
    """Most tests change the database behind the server's back and read a page at once, which no caller can do. They
    get a new computation for every read; a test marked shared_pages (test_console_cost.py) sees what a site does."""
    if not request.node.get_closest_marker("shared_pages"):
        from server import page_cache
        monkeypatch.setattr(page_cache, "SHARING", False)
    yield


@pytest.fixture(autouse=True, scope="session")
def chinese_browser():
    """The pages follow the browser's language. The tests read the Chinese page unless they name a locale themselves."""
    try:
        from playwright import async_api, sync_api
    except ImportError:
        yield
        return
    patch = pytest.MonkeyPatch()
    for kind in (sync_api.Browser, async_api.Browser):
        for name in ("new_context", "new_page"):
            def made(self, *args, _real=getattr(kind, name), **kwargs):
                return _real(self, *args, **kwargs | {"locale": kwargs.get("locale") or "zh-CN"})
            patch.setattr(kind, name, made)
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def no_server_look(monkeypatch):
    """Opening or agreeing to a merge compares it with main over the network at once. Tests have none. The tests of
    that check (test_merge_look.py) turn it on for a repository on this disk."""
    from server import letters, merge_look
    monkeypatch.setattr(merge_look, "server_side", False)
    monkeypatch.setattr(letters, "server_side", False)
