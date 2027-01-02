"""Content proofs for loose files from continued tasks."""
import hashlib
import zipfile
from pathlib import Path

import pytest

from worker import task_inventory, task_preserve


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def unpacked(root, count):
    root.mkdir(parents=True)
    archive = root / "候选.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for i in range(count):
            z.writestr(f"公开候选/{i}.txt", f"row {i}")
    with zipfile.ZipFile(archive) as z:
        z.extractall(root)
    return archive, root / "公开候选"


def classify(path, ready):
    tree = task_inventory.Inventory(path)
    secrets, files, sessions = task_preserve.classify(path, {"ready_hashes": ready}, None, tree, {})
    assert not secrets and not sessions
    return files


def test_previous_zip_preserves_only_changed_and_new(tmp_path):
    archive, folder = unpacked(tmp_path / "previous-outputs", 1000)
    changed, new = folder / "1.txt", folder / "新文件.txt"
    changed.write_text("edit!")
    new.write_text("new")
    (folder / "2.txt").rename(folder / "改名.txt")
    files = classify(tmp_path, {"原始文件.zip": [digest(archive)]})
    assert len(files) == 2
    assert set(files) == {changed, new}


def test_damaged_zip_never_credits_even_its_readable_members(tmp_path):
    archive, folder = unpacked(tmp_path / "previous-outputs-copy", 3)
    # Keep a readable directory and two good entries. The very last CRC fails.
    with zipfile.ZipFile(archive) as z:
        info = z.infolist()[-1]
    raw = bytearray(archive.read_bytes())
    raw[info.header_offset + 30 + len(info.filename.encode()) + 1] ^= 1
    archive.write_bytes(raw)
    assert set(classify(tmp_path, {"saved.zip": [digest(archive)]})) == set(folder.iterdir())


def test_missing_or_unconfirmed_zip_keeps_extracted_files(tmp_path):
    archive, folder = unpacked(tmp_path / "previous-outputs-copy", 3)
    assert set(classify(tmp_path, {})) == {archive, *folder.iterdir()}
    ready = {"saved.zip": [digest(archive)]}
    archive.rename(tmp_path / "elsewhere.zip")
    assert set(classify(tmp_path, ready)) == set(folder.iterdir())


def test_zip_proof_does_not_cover_other_work_or_formal_outputs(tmp_path):
    archive, folder = unpacked(tmp_path / "previous-outputs-copy", 3)
    original = folder / "0.txt"
    formal, other = tmp_path / "outputs/result.txt", tmp_path / "previous-outputs2/result.txt"
    for path in formal, other:
        path.parent.mkdir()
    formal.write_bytes(original.read_bytes())
    other.write_bytes((folder / "1.txt").read_bytes())
    assert set(classify(tmp_path, {"saved.zip": [digest(archive)]})) == {formal, other}


def test_only_live_receipts_can_cover_a_zip_and_its_members(tmp_path):
    archive, folder = unpacked(tmp_path / "previous-outputs", 3)
    facts = {"uploaded_hashes": {"old.zip": [digest(archive)]}, "ready_hashes": {}}
    tree = task_inventory.Inventory(tmp_path)
    _, files, _ = task_preserve.classify(tmp_path, facts, None, tree, {})
    assert set(files) == {archive, *folder.iterdir()}
    facts["ready_hashes"]["old.zip"] = [digest(archive)]
    archive.write_bytes(b"changed")
    assert set(classify(tmp_path, facts["ready_hashes"])) == {archive, *folder.iterdir()}


def test_200_after_dedup_keeps_individual_package_and_checks_secrets(tmp_path):
    archive, folder = unpacked(tmp_path / "previous-outputs", 3)
    secret = folder / ".env"
    secret.write_text("row 1")
    release = tmp_path / "release.tar"
    release.write_text("package")
    (tmp_path / "second-copy").write_bytes(release.read_bytes())
    for i in range(199):
        (tmp_path / f"{i}.txt").write_text(str(i))
    tree = task_inventory.Inventory(tmp_path)
    facts = {"previous_hashes": [digest(archive)]}
    secrets, files, _ = task_preserve.classify(tmp_path, facts, None, tree, {})
    assert set(secrets) == {secret}
    assert len(files) == 200 and files[release] == Path("release.tar")


def test_old_packet_checks_inventory_again_before_retiring(tmp_path):
    slot = task_preserve.private(tmp_path, "task")
    container = task_preserve.private(slot, "outputs", "business-data")
    previous = task_preserve.private(container, "previous-outputs")
    original = previous / "sample.txt"
    original.write_bytes(b"before")
    facts = {"previous_hashes": [digest(original)]}
    before, matched = task_preserve.old_matches(slot, container, facts)
    original.write_bytes(b"edited")
    with pytest.raises(task_preserve.Keep):
        task_preserve.prune_previous(slot, before, matched)
    assert original.read_bytes() == b"edited"
