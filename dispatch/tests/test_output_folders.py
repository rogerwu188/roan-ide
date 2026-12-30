"""Only synthetic products and in-memory storage."""
import asyncio
import io
import os
import zipfile

import httpx
import pytest

from worker import attachments as att


@pytest.fixture
def product(tmp_path, monkeypatch):
    tree = tmp_path / "outputs" / "海岛"
    tree.mkdir(parents=True)
    (tree / "图").mkdir()
    (tree / "图/鱼.txt").write_bytes(b"fish")
    return tree


def upload(tree, monkeypatch, limit=3 << 20, **options):
    events, data = [], {}

    async def post(path, body):
        if path.endswith("attachments"):
            return httpx.Response(201, json={"id": "a", "name": body["name"], "upload": {"url": body["name"]}})
        return httpx.Response(200)

    async def emit(kind, payload):
        events.append(payload)

    monkeypatch.setattr(att, "_put", lambda url, content, mime: data.update({url: bytes(content)}))
    asyncio.run(att.upload_outputs(tree.parent.parent, post, "t", "w", limit, emit, **options))
    return data, events


def test_folder_baseline_and_safe_members(product, monkeypatch):
    tree = product
    outside = tree.parent.parent / "private"
    outside.write_bytes(b"outside")
    (tree / "link").symlink_to(outside)
    (tree / "dir").symlink_to(tree.parent.parent)
    (tree.parent / "escape").symlink_to(tree.parent.parent)
    for name in (".git", "node_modules", "__pycache__", ".venv", "venv", "python"):
        (tree / name).mkdir()
        (tree / name / "x").write_bytes(b"excluded")
    (tree / "python/pyvenv.cfg").touch()
    base = att.output_baseline(tree.parent.parent)
    (tree / "图/鱼.txt").write_bytes(b"fish")
    assert upload(tree, monkeypatch, baseline=base) == ({}, [])
    (tree / "图/鱼.txt").write_bytes(b"swim")
    (tree.parent / "a.txt").write_text("plain")
    data, events = upload(tree, monkeypatch, baseline=base)
    assert set(data) == {"海岛.zip", "a.txt"} and data["a.txt"] == b"plain"
    with zipfile.ZipFile(io.BytesIO(data["海岛.zip"])) as z:
        assert z.comment == att.FOLDER_MARK
        assert z.namelist() == ["海岛/", "海岛/图/", "海岛/图/鱼.txt"]
        assert z.read("海岛/图/鱼.txt") == b"swim"


def test_secrets_cross_chunks_and_quota(product, monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_WORKER_TOKEN", "test-own-secret")
    (product / "hidden").write_bytes(b"x" * (att.MB - 3) + b"test-own-secret")
    (product.parent / "海岛.zip").write_bytes(b"own file")
    monkeypatch.setattr(att, "MAX_OUTPUTS", 1)
    data, events = upload(product, monkeypatch)
    assert any("凭据" in e.get("skipped", "") for e in events)
    with zipfile.ZipFile(io.BytesIO(data["海岛-1.zip"])) as z:
        assert not any("hidden" in n for n in z.namelist())
        assert z.read("海岛/图/鱼.txt") == b"fish"
    with zipfile.ZipFile(io.BytesIO(data["其余产物-1件.zip"])) as z:
        assert z.read("海岛.zip") == b"own file"


def test_large_folder_limits_and_thread(product, monkeypatch):
    with (product / "huge").open("wb") as f:
        f.truncate(3 << 30)
    data, events = upload(product, monkeypatch)
    assert not data and events[0]["skipped"] == "too large"
    (product / "huge").write_bytes(os.urandom(2 << 20))
    import threading
    main = threading.get_ident()
    seen = []

    def free(where):
        assert threading.get_ident() != main
        seen.append(where)
        return att.RESERVE + (5 << 20) if len(seen) < 3 else att.RESERVE
    monkeypatch.setattr(att, "_free", free)
    with pytest.raises(att.AttachmentError, match="磁盘"):
        upload(product, monkeypatch)
    assert len(seen) == 3 and not list(seen[0].iterdir())


def test_unreadable_member_and_link_swap(product, monkeypatch):
    real = os.open

    def denied(path, *args, **kwargs):
        if str(path) == "鱼.txt":
            raise PermissionError
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, "open", denied)
    data, events = upload(product, monkeypatch)
    assert not data and "readable" in events[0]["skipped"]
    monkeypatch.setattr(os, "open", real)
    original = att.folder_snapshot

    def swap(path, *args):
        path.rename(path.with_name("original"))
        path.symlink_to(path.parent.parent)
        return original(path, *args)
    monkeypatch.setattr(att, "folder_snapshot", swap)
    assert not upload(product, monkeypatch)[0]


def test_cleanup_requires_exact_folder_receipt(product, monkeypatch):
    from worker import evict
    tally = {}
    data, _ = upload(product, monkeypatch, tally=tally)
    import hashlib
    facts = dict(outputs="uploaded", uploaded_hashes={"海岛.zip": [hashlib.sha256(data["海岛.zip"]).hexdigest()]})
    work = product.parent.parent
    assert not evict.outputs_uploaded(work, facts)
    facts.update(folder_hashes=tally["folder_hashes"])
    assert evict.outputs_uploaded(work, facts)
    (product / "图/鱼.txt").write_bytes(b"edited")
    assert not evict.outputs_uploaded(work, facts)


def test_previous_archive_never_escapes(tmp_path, monkeypatch):
    target = tmp_path / "outside"
    def malicious(files, workdir):
        out = workdir / "attachments/archive.zip"
        out.parent.mkdir()
        with zipfile.ZipFile(out, "w") as z:
            z.comment = att.FOLDER_MARK
            z.writestr(str(target), b"no")
        return [dict(name=out.name, path="attachments/archive.zip")]
    monkeypatch.setattr(att, "download_inputs", malicious)
    folder, warnings = att.restore_previous([{}], tmp_path)
    assert warnings == ["archive.zip"] and not target.exists()
