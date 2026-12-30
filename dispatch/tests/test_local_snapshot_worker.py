"""Local project snapshot protocol. Isolated storage and synthetic executor, no external services."""
import asyncio
import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest

from adapters.codex import CodexAdapter
from common import local_snapshot as protocol
from test_task_result_usage import runtime  # noqa: F401
from worker import attachments as att, local_snapshot as local


def pack(**fields):
    payload = {"version": 1, "id": "ab" * 16, "files": [
        {"path": "src/你好.txt", "text": "原文\r\n"}, {"path": "old", "text": "remove"}]}
    return json.dumps(payload | fields, ensure_ascii=False).encode()


def restore(work, data=None):
    source = work / att.IN_DIR / local.INPUT
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(pack() if data is None else data)
    return local.restore(work)


def test_roundtrip(tmp_path):
    original = restore(tmp_path)
    project = tmp_path / "project"
    assert (project / "src/你好.txt").read_bytes() == "原文\r\n".encode()
    # Neither changing the attachment nor creating a forged output may change the baseline.
    (tmp_path / att.IN_DIR / local.INPUT).write_bytes(b"{}")
    (tmp_path / att.OUT_DIR).mkdir()
    (tmp_path / att.OUT_DIR / local.OUTPUT).write_bytes(b"forged")
    (project / "old").unlink()
    (project / "src/你好.txt").write_bytes("修改\n".encode())
    (project / "added").touch()
    assert json.loads(local.changes(tmp_path, original)) == {
        "version": 1, "id": "ab" * 16, "changes": [
            {"path": "added", "text": ""}, {"path": "old", "text": None},
            {"path": "src/你好.txt", "text": "修改\n"}]}


def test_skipped_paths_are_never_mistaken_for_deletions(tmp_path):
    original = restore(tmp_path)
    project = tmp_path / "project"
    for name in ("node_modules/file", "src/.env", "src/api-token.json", "build/generated"):
        file = project / name
        file.parent.mkdir(exist_ok=True)
        file.write_text("ignored")
    skipped = []
    assert protocol.parse_changes(local.changes(tmp_path, original, skipped=skipped)) == ("ab" * 16, {})
    assert sorted(skipped) == ["build/generated", "src/.env", "src/api-token.json"]
    (project / "old").unlink()
    with pytest.raises(att.AttachmentError, match="删除"):
        local.changes(tmp_path, original, skipped=[])


def test_deleting_a_file_after_running_tests_and_installing_dependencies(tmp_path):
    original = restore(tmp_path)
    project = tmp_path / "project"
    (project / "old").unlink()
    for path in ("src/__pycache__", ".pytest_cache", ".mypy_cache", "node_modules", "vendor", ".venv"):
        tree = project / path
        tree.mkdir()
        (tree / "cached.bin").write_bytes(b"\x00\xff")
    skipped = []
    assert protocol.parse_changes(local.changes(tmp_path, original, skipped=skipped)) == ("ab" * 16, {"old": None})
    assert not skipped


@pytest.mark.parametrize("tree,kind", [("target", "hardlink"), ("dist", "symlink"), (".next", "many"),
                                       ("build", "many"), (".git", "metadata"), ("build/.git", "metadata")])
def test_excluded_tree_never_reads_links_or_exhausts_the_manifest(tmp_path, tree, kind):
    original = restore(tmp_path)
    project = tmp_path / "project"
    root = project / tree
    root.mkdir(parents=True)
    (project / "old").write_text("changed")
    if kind == "hardlink":
        os.link(tmp_path / att.IN_DIR / local.INPUT, root / "linked")
    elif kind == "symlink":
        try:
            (root / "linked").symlink_to(tmp_path / att.IN_DIR, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            import _winapi
            _winapi.CreateJunction(str(tmp_path / att.IN_DIR), str(root / "linked"))
    elif kind == "many":
        for n in range(local.MAX_FILES + 1):
            (root / str(n)).touch()
    else:
        (root / "config").touch()
        (root / "objects").mkdir()
        (root / "objects/ignored").touch()
    skipped = []
    assert protocol.parse_changes(local.changes(tmp_path, original, skipped=skipped)) == ("ab" * 16, {"old": "changed"})
    assert skipped == [tree + "/" if kind in ("many", "metadata") else tree + "/linked"]
    if tree == "build":
        (project / "old").rename(root / "old")
        with pytest.raises(att.AttachmentError, match="删除.*build/"):
            local.changes(tmp_path, original, skipped=[])


def test_second_worker_restores_new_version_in_fresh_directory(tmp_path):
    a, b = tmp_path / "station-a", tmp_path / "station-b"
    a.mkdir()
    b.mkdir()
    first = restore(a)
    (a / "project/old").write_bytes(b"first turn")
    key, delta = protocol.parse_changes(local.changes(a, first))
    assert key == first[0]
    version = "cd" * 16
    files = first[1] | delta
    restored = restore(b, pack(id=version, files=[dict(path=p, text=t) for p, t in files.items()]))
    assert (b / "project/old").read_bytes() == b"first turn"
    (b / "project/old").unlink()
    assert protocol.parse_changes(local.changes(b, restored)) == (version, {"old": None})
    assert (a / "project/old").read_bytes() == b"first turn"


def test_refuse_linked_input(tmp_path):
    source = tmp_path / att.IN_DIR / local.INPUT
    source.parent.mkdir()
    outside = tmp_path / "external"
    outside.write_bytes(pack())
    os.link(outside, source)
    with pytest.raises(att.AttachmentError):
        local.restore(tmp_path)
    assert not (tmp_path / "project").exists()


def test_empty_diff_and_no_directory_reuse(tmp_path):
    original = restore(tmp_path)
    assert json.loads(local.changes(tmp_path, original))["changes"] == []
    with pytest.raises(att.AttachmentError):
        restore(tmp_path)


@pytest.mark.parametrize("path", ["../escape", "/home/file", "C:/file", "a\\b", "a//b", "bad.", "AUX.txt",
                                  "file:stream", "a/b ", "a/\n", "a/./b", "dir/" * 64 + "b",
                                  "x/.git/config", "src/.env", "token.txt", "abc.pem", "src/dist/X",
                                  "LPT²", "a" * 256])
def test_bad_paths(tmp_path, path):
    with pytest.raises(att.AttachmentError):
        restore(tmp_path, pack(files=[dict(path=path, text="x")]))
    assert not (tmp_path / "project").exists()


@pytest.mark.parametrize("value", [b"{}", b"\xff", b"not json", pack(version=True), pack(id="bad"), pack(files=[]),
                                   pack(files=[dict(path="x", text=None)]),
                                   pack(files=[dict(path="x", text="-----BEGIN RSA PRIVATE KEY-----")]),
                                   pack(files=[dict(path="x", text="a\x00b")]),
                                   pack(files=[dict(path="x", text="a"), dict(path="X", text="b")]),
                                   pack(files=[dict(path="é", text="a"), dict(path="e\u0301", text="b")]),
                                   pack(files=[dict(path="x", text="a"), dict(path="x/y", text="b")])],
                         ids=["shape", "encoding", "json", "version", "id", "empty", "text", "key", "nul",
                              "duplicate", "normalized", "conflict"])
def test_bad_inputs(tmp_path, value):
    with pytest.raises(att.AttachmentError):
        restore(tmp_path, value)


@pytest.mark.parametrize("changes", [
    [{"path": "../outside", "text": None}], [{"path": "/root", "text": "file"}],
    [{"path": "src/file", "text": "ok", "link": "other"}],
    [{"path": "src/.env", "text": None}], [{"path": "main", "text": {"target": "link"}}],
    [{"path": "a", "text": None}, {"path": "A", "text": "conflict"}],
    [{"path": "a", "text": ""}, {"path": "a/b", "text": "conflict"}],
])
def test_strict_changes(changes):
    data = json.dumps(dict(version=1, id="ab" * 16, changes=changes)).encode()
    with pytest.raises(ValueError):
        protocol.parse_changes(data)


def test_snapshot_and_changes_reject_duplicate_fields_and_bounds(monkeypatch):
    for field, parse in (("files", protocol.parse_snapshot), ("changes", protocol.parse_changes)):
        with pytest.raises(ValueError):
            parse((b'{"id":"' + b"a" * 32 + b'","version":1,"' + field.encode()
                   + b'":[{"path":"src","text":"x","path":"ok"}]}'))
        with monkeypatch.context() as patch:
            patch.setattr(protocol, "MAX_FILE", 3)
            limited = json.dumps({"version": 1, "id": "a" * 32, field: [{"path": "src", "text": "中文"}]}).encode()
            with pytest.raises(ValueError):
                parse(limited)
            patch.setattr(protocol, "MAX_FILE", 6)
            assert parse(limited)[1] == {"src": "中文"}
            patch.setattr(protocol, "MAX_BYTES", len(limited) - 1)
            with pytest.raises(ValueError):
                parse(limited)


def test_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(protocol, "MAX_FILE", 6)
    with pytest.raises(att.AttachmentError):
        restore(tmp_path, pack(files=[dict(path="a", text="中文A")]))
    monkeypatch.setattr(protocol, "MAX_FILE", 10)
    monkeypatch.setattr(protocol, "MAX_FILES", 1)
    with pytest.raises(att.AttachmentError):
        restore(tmp_path)
    monkeypatch.setattr(protocol, "MAX_FILES", 2)
    monkeypatch.setattr(local, "MAX_FILES", 2)
    monkeypatch.setattr(local, "MAX_BYTES", len(pack()) - 1)
    with pytest.raises(att.AttachmentError):
        restore(tmp_path)
    monkeypatch.setattr(local, "MAX_BYTES", len(pack()))
    base = restore(tmp_path)
    (tmp_path / "project/new").touch()
    with pytest.raises(att.AttachmentError):
        local.changes(tmp_path, base)


@pytest.mark.parametrize("bad", [{"repo": "team/repo"}, {"native_session_id": "bad"}, {"session_key": "other"},
                                 {"workdir": "/other"}, {"psession": "name"}, {"wb_previous": "previous"},
                                 {"push": True}, {"attachments": []}, {"local_snapshot": "true"},
                                 {"attachments": [dict(name=local.INPUT, size=local.MAX_BYTES + 1)]}])
def test_independent_snapshot_lease(bad):
    fields = dict(local_snapshot=True, attachments=[dict(name=local.INPUT, size=100)])
    local.check_task(fields)
    with pytest.raises(att.AttachmentError):
        local.check_task(fields | bad)


def station(main, root, worker_id, post):
    worker = main.Worker.__new__(main.Worker)
    worker.__dict__.update(worker_id=worker_id, work_root=root, stopping=False, post=post,
                           retrying={}, live_adapters={}, busy_dirs=set(), adapters=["codex"],
                           record=lambda *a: None, forget=lambda *a: None, task_residue=lambda *a: None)
    return worker


def simulate(tmp_path, monkeypatch, failure="", recorded=None):
    from contextlib import nullcontext
    from worker import main

    assert local.FEATURE in main.lease_payload("worker")["features"]
    events, launched, uploaded = [], [], []
    body = b"{}" if failure == "bad_input" else pack()

    async def post(path, fields):
        if path.endswith("/attachments"):
            assert fields["name"] == local.OUTPUT
            if failure == "upload":
                return httpx.Response(400)
            if failure == "recovery":
                return httpx.Response(503)
            return httpx.Response(201, json=dict(name=local.OUTPUT, id="out", upload={"url": "memory"}))
        events.append((path, fields))
        return httpx.Response(200)

    class Adapter(CodexAdapter):
        async def submit(self, prompt, cwd, resume=None):
            launched.append(Path(cwd))
            assert not self.trusted and not resume
            assert local.NOTE in prompt and att.OUTPUT_NOTE not in prompt
            assert (Path(cwd) / "project/old").read_bytes() == b"remove"
            project = Path(cwd) / "project"
            folder = Path(cwd) / att.OUT_DIR / "ignored"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "private.txt").write_bytes(b"local only")
            if failure == "move":
                (project / "build").mkdir()
                (project / "old").rename(project / "build/old")
            elif failure == "skipped":
                for name in ("design-tokens.css", "src/.env", "src/api-token.json"):
                    (project / name).write_bytes(b"must stay local")
            else:
                (project / "old").write_bytes(b"\0" if failure == "invalid" else b"changed")

        async def result(self):
            return dict(ok=failure != "adapter", exit_code=int(failure == "adapter"), final_text="done")

    def download(*args, **kwargs):
        return nullcontext(httpx.Response(200, content=body))

    worker = station(main, tmp_path, "worker", post)
    monkeypatch.setitem(main.ADAPTERS, "codex", Adapter)
    monkeypatch.setattr(att.httpx, "stream", download)
    monkeypatch.setattr(att, "_put", lambda url, data, mime: uploaded.append(json.loads(bytes(data))))
    monkeypatch.setenv("AGENT_RUNTIME_TRUST_MODE", "internal")
    old = tmp_path / "synthetic/project"
    old.mkdir(parents=True)
    (old / "old").write_bytes(b"different")
    attachment = dict(name=local.INPUT, size=len(body), url="memory", sha256=hashlib.sha256(body).hexdigest())
    if failure == "bad_hash":
        attachment["sha256"] = "0" * 64
    task = dict(id="synthetic", adapter="codex", prompt="test", trusted=True, attempt=2,
                local_snapshot=True, attachments=[attachment])
    if failure == "recovery":
        def save(worker, run, name, snap, ids):
            data = snap.read(0, snap.size)
            return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

        monkeypatch.setenv("AGENT_RUNTIME_DELIVERY_RETRY_SECONDS", "0")
        monkeypatch.setattr(main.outbox, "save", save)
        task["recovery_run"] = "test-run"
    asyncio.run(asyncio.wait_for(worker.run_task(task), 6))
    assert (old / "old").read_bytes() == b"different"
    assert events[-1][0] == "/w/tasks/synthetic/complete"
    if recorded is not None:
        recorded.extend(e for path, fields in events if path.endswith("/events") for e in fields["events"])
    return launched, uploaded, events[-1][1]


def test_local_lease_retry_roundtrip(tmp_path, monkeypatch):
    launched, uploaded, result = simulate(tmp_path, monkeypatch)
    assert launched == [tmp_path / "synthetic-retry-1"]
    assert uploaded == [dict(version=1, id="ab" * 16, changes=[dict(path="old", text="changed")])]
    assert result["status"] == "succeeded"
    assert result["result"]["outputs"] == [local.OUTPUT]


@pytest.mark.parametrize("case", ["skipped", "move"])
def test_local_skipped_output_is_reported_and_move_is_blocked(tmp_path, monkeypatch, case):
    events = []
    _, uploaded, result = simulate(tmp_path, monkeypatch, case, recorded=events)
    skipped = ["build/old"] if case == "move" else ["design-tokens.css", "src/.env", "src/api-token.json"]
    assert result["result"]["local_snapshot_skipped"] == skipped
    assert all(name in result["result"]["final_text"] for name in skipped)
    assert any(e["payload"].get("local_snapshot_skipped") == skipped for e in events if e["kind"] == "attachment")
    assert "must stay local" not in json.dumps([result, events, uploaded])
    if case == "move":
        assert not uploaded
        assert result["status"] == "failed" and result["error_code"] == "LOCAL_CHANGES_INVALID"
        assert "删除" in result["error_msg"] and "build/old" in result["error_msg"]
    else:
        assert result["status"] == "succeeded"
        assert uploaded == [dict(version=1, id="ab" * 16, changes=[])]


def test_transient_upload_offers_recovery(tmp_path, monkeypatch):
    _, uploaded, result = simulate(tmp_path, monkeypatch, "recovery")
    assert not uploaded and result["status"] == "succeeded"
    assert result["missing"] == 1 and result["recovery"][0]["name"] == local.OUTPUT
    assert result["recovery"][0]["size"] > 0


@pytest.mark.parametrize("failure, code", [("invalid", "LOCAL_CHANGES_INVALID"), ("adapter", "AGENT_FAILED"),
                                           ("bad_input", "LOCAL_SNAPSHOT_INVALID"), ("bad_hash", "ATTACHMENT_SHA256"),
                                           ("upload", "LOCAL_CHANGES_UPLOAD")])
def test_local_lease_failure(tmp_path, monkeypatch, failure, code):
    launched, uploaded, result = simulate(tmp_path, monkeypatch, failure)
    assert bool(launched) == (failure not in {"bad_input", "bad_hash"})
    assert not uploaded
    assert result["status"] == "failed" and result["error_code"] == code


def test_upload_only_generated_bytes(tmp_path, monkeypatch):
    (tmp_path / att.OUT_DIR).mkdir()
    (tmp_path / att.OUT_DIR / local.OUTPUT).write_bytes(b"forged")
    (tmp_path / att.OUT_DIR / "another").write_bytes(b"ignore")
    uploads = []

    async def post(path, fields):
        if path.endswith("/attachments"):
            return httpx.Response(201, json=dict(name=fields["name"], id="out", upload={"url": "memory"}))
        return httpx.Response(200)

    monkeypatch.setattr(att, "_put", lambda url, data, mime: uploads.append(bytes(data)))
    monkeypatch.setattr("adapters.base.own_secrets", lambda: {"test-secret"})
    for value in (b"safe", b"test-secret", b"x" * 31):
        asyncio.run(att.upload_outputs(tmp_path, post, "tid", "worker", 30, generated=(local.OUTPUT, value)))
    assert uploads == [b"safe"]


def test_api_worker_roundtrip(runtime, tmp_path, monkeypatch):
    """Real lease, task runner, presigned file transfer, final receipt and download, using a local fake S3."""
    from test_local_snapshot_api import TWO, WORKER, order, poll, setup_project, upgrade, upload
    from worker import main

    server, client, _ = runtime
    headers = setup_project(server, client)
    upgrade(client)
    body = order(upload(client, headers)) | {"adapter": "codex"}
    sent = client.post("/v1/tasks", headers=headers, json=body)
    assert sent.status_code == 201
    tid = sent.json()["id"]
    lease = poll(client, TWO, main.worker_features())
    assert lease["id"] == tid and lease["local_snapshot"]

    async def post(path, fields):
        return client.post(path, headers=WORKER, json=fields)

    class Adapter(CodexAdapter):
        async def submit(self, prompt, cwd, resume=None):
            assert local.NOTE in prompt and not resume
            file = Path(cwd) / "project/src/示例.py"
            assert file.read_bytes() == b"x=1"
            file.write_bytes(b"x=2\n")

        async def result(self):
            return dict(ok=True, exit_code=0, final_text="done")

    monkeypatch.setitem(main.ADAPTERS, "codex", Adapter)
    root = tmp_path / "worker"
    root.mkdir()
    worker = station(main, root, TWO, post)
    asyncio.run(asyncio.wait_for(worker.run_task(lease), 15))
    receipt = client.get(f"/v1/tasks/{tid}", headers=headers).json()
    assert receipt["status"] == "succeeded", receipt.get("error_code")
    output, = [item for item in receipt["attachments"] if item["role"] == "output"]
    assert output["name"] == local.OUTPUT
    data = httpx.get(output["download_url"]).content
    assert hashlib.sha256(data).hexdigest() == output["sha256"]
    assert json.loads(data) == dict(version=1, id="a" * 32, changes=[dict(path="src/示例.py", text="x=2\n")])


@pytest.mark.parametrize("bad", ["hardlink", "symlink", "binary", "private", "missing", "large"])
def test_unsafe_output_is_never_a_deletion(tmp_path, bad):
    base = restore(tmp_path)
    old = tmp_path / "project/old"
    if bad in ("symlink", "hardlink"):
        old.unlink()
        if bad == "hardlink":
            os.link(tmp_path / att.IN_DIR / local.INPUT, old)
        else:
            try:
                old.symlink_to(tmp_path / att.IN_DIR / local.INPUT)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1314:
                    raise
                # A directory junction is a Windows reparse point and needs no symlink privilege.
                import _winapi
                _winapi.CreateJunction(str(tmp_path / att.IN_DIR), str(old))
    elif bad == "missing":
        old.parent.rename(tmp_path / "other")
    else:
        old.write_bytes({"binary": b"\xff", "private": b"-----BEGIN PRIVATE KEY-----",
                         "large": b"x" * (local.MAX_FILE + 1)}[bad])
    with pytest.raises(att.AttachmentError) as failure:
        local.changes(tmp_path, base)
    if bad != "missing":
        assert "old" in str(failure.value) and str(tmp_path) not in str(failure.value)
