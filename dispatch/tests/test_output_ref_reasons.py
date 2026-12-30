"""OUTPUT-REF-404: same dispatcher, same project, ready outputs must not get a bare 404.

Local TestClient, temporary SQLite, loopback fake S3 (the output_refs `site` fixture). Synthetic data only.
"""
import hashlib

import httpx
import pytest
from fastapi.testclient import TestClient
from test_output_refs import site  # noqa: F401

from server import continuation


def output(post, tid, wid, name, data=b"x"):
    path = f"/w/tasks/{tid}/attachments"
    r = post(path, worker_id=wid, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
    assert r.status_code == 201, r.text
    a = r.json()
    assert httpx.put(a["upload"]["url"], content=data).is_success
    assert post(path + "/" + a["id"] + "/complete", worker_id=wid).is_success
    return a


def run(post, wid="first:sim"):
    tid = post("/v1/tasks", prompt="make files", adapter="codex").json()["id"]
    assert post("/w/lease?wait=0", worker_id=wid).json()["task"]["id"] == tid
    return tid


def refs(tid, files):
    return [dict(task_id=tid, attachment_id=a["id"]) for a in files]


def test_outputs_of_an_earlier_attempt(site):
    """The real 404: a requeued/resumed task's leased_at moved on, so files of the earlier lease were refused."""
    s, fake, post, ref, a, upload = site
    tid = run(post)
    first = [output(post, tid, "first:sim", f"part{i}.md") for i in range(5)]
    s.unlease(tid, "first:sim")
    assert post("/w/lease?wait=0", worker_id="second:sim").json()["task"]["id"] == tid
    second = [output(post, tid, "second:sim", f"more{i}.md") for i in range(5)]
    assert post(f"/w/tasks/{tid}/complete", worker_id="second:sim", status="succeeded", result={}).is_success
    r = post("/v1/tasks", prompt="fix", output_refs=refs(tid, first + second))
    assert r.status_code == 201, r.text
    child = r.json()["id"]
    assert len(s.task_attachments(child)) == 10
    # The lease-time recheck agrees with submission.
    task = post("/w/lease?wait=0", worker_id="first:sim").json()["task"]
    assert task and task["id"] == child and len(task["attachments"]) == 10


def test_file_not_from_the_lease_holder_stays_unavailable(site):
    s, fake, post, ref, a, upload = site
    tid = run(post)
    b = output(post, tid, "first:sim", "part.md")
    s.db.run("UPDATE attachments SET created_by='second:sim' WHERE id=?", b["id"])
    r = post("/v1/tasks", prompt="fix", output_refs=refs(tid, [b]))
    assert r.status_code == 404 and r.json()["error_code"] == "OUTPUT_REF_UNAVAILABLE", r.text
    s.db.run("UPDATE attachments SET created_by='first:sim', created_at=? WHERE id=?",
             "2000-01-01T00:00:00.000000Z", b["id"])
    assert post("/v1/tasks", prompt="fix", output_refs=refs(tid, [b])).status_code == 404


ORDINARY = """sampleproject-engine-linux-x86_64-65c1550dffed.tar.gz
sampleproject-engine-darwin-arm64-65c1550dffed.tar.gz
sampleproject-engine-windows-amd64-v1.12.3-7ab1096.zip
sampleproject_worker-2.14.0-cp311-cp311-manylinux2014_x86_64.whl
sampleproject-server_1.8.2-rc1_linux_aarch64_20261224.deb
sampleproject-admin-console-release-2026-12-24-7ab109626e.tgz
sampleproject-engine-linux-musl-x64-20261224T103000Z.tar.xz
sampleproject-engine-v2.3.1-14-g65c1550-linux-riscv64.tar.zst
sampleproject-Desktop-Setup-win32-x64-20261224.exe
engine-benchmark-report-ubuntu2204-py311-65c1550.html
sampleproject-linux-amd64-patch-20261224.diff
task-output-linux-arm64-7ab1096.log
sampleproject-native-linux-x86_64-65c1550dffed.so""".splitlines()

# Synthetic values in the shape of real credentials. (name, rule named in the message)
PREFIX, LONG, AUTH, LINK = "密钥或令牌前缀", "疑似密钥的连续字符", "授权头或接口密钥字样", "连接地址"
KEY_SHAPED = [
    ("sk-Ab3dE6.txt", PREFIX), ("backup_sk-linux-build.txt", PREFIX), ("mysk-Ab3dE6gH9.txt", PREFIX),
    ("ghp_example.txt", PREFIX), ("github_pat_11ABCDE.txt", PREFIX), ("ark_c_0a1b2c3d.txt", PREFIX),
    ("AKIA_EXAMPLE.csv", PREFIX), ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln.txt", PREFIX),
    ("sampleproject-linux-" + "0a1b2c3d" * 4 + ".txt", LONG),                       # 32 hex characters
    ("sampleproject-linux-65c1550dffed-7ab109626eaa-0123456789ab.txt", LONG),       # hex split into short groups
    ("AB3D-EF6H-IJ9L-MN2P-QR5T-UV8X.txt", LONG), ("ABCD-EFGH-IJKL-MNOP-QRST-UVWX.txt", LONG),
    ("dGhpc19pc19h-X2ZpeHR1cmU_Zm9v.txt", LONG), ("qwrtpsdfghjklzxcvbnmqwrtp.txt", LONG),
    ("0f8fad5b-d9cb-469f-a165-70867728950e.txt", "会话编号"),
    ("Authorization_Basic_abc.txt", AUTH), ("bearer-abc.txt", AUTH), ("api-key-abc.txt", AUTH),
    ("postgres://user:pw@db.example/x", LINK), ("server.pem", "凭证文件类型"), (".env", "凭证文件类型"),
    ("db_password.txt", "凭据相关词语"), ("ops@example.org.txt", "邮箱"), ("a/b.txt", "路径符号"), ("a  b.txt", "多余空白"),
]


def test_ordinary_file_names_are_accepted(site):
    s, fake, post, ref, a, upload = site
    tid = run(post)
    files = [output(post, tid, "first:sim", name) for name in ORDINARY]
    assert post(f"/w/tasks/{tid}/complete", worker_id="first:sim", status="succeeded", result={}).is_success
    r = post("/v1/tasks", prompt="fix", output_refs=refs(tid, files))
    assert r.status_code == 201, r.text
    assert sorted(x["name"] for x in s.task_attachments(r.json()["id"])) == sorted(ORDINARY)


def test_name_problem_classes(site):
    s = site[0]
    problem = s.wb_turns.name_problem
    for name, rule in KEY_SHAPED:
        assert problem(s, name) == f"命中「{rule}」规则", name
        assert not s.wb_turns.safe_name(s, name)
    assert problem(s, "a." * 100) is None and problem(s, "a." * 100 + "b") == "长度超过 200 个字符"


def test_text_redaction_is_unchanged(site):
    """Only file names are judged part by part; the same string inside a prompt or a summary is still hidden."""
    s = site[0]
    assert continuation.excerpt(s, "see " + ORDINARY[0], [], 200) == "see [已隐藏].tar.gz"


def test_too_long_is_told_apart(site, monkeypatch):
    s, fake, post, ref, a, upload = site
    tid = run(post)
    b = output(post, tid, "first:sim", "part.md")
    s.db.run("UPDATE attachments SET name=? WHERE id=?", "a." * 100 + "md", b["id"])   # uploads are cut to 120
    monkeypatch.setattr(s, "check_object", lambda a: None)   # the renamed row no longer matches its stored object
    r = post("/v1/tasks", prompt="fix", output_refs=refs(tid, [b]))
    assert r.status_code == 422 and r.json()["error_code"] == "OUTPUT_REF_NAME", r.text
    assert "长度超过" in r.json()["error_msg"] and "命中" not in r.json()["error_msg"]


@pytest.mark.parametrize("name,rule", [
    ("tokenizer.json", "凭据相关词语"), ("server.key", "凭证文件类型"), ("secret_scan.txt", "凭据相关词语"),
    ("a" * 150 + ".md", LONG), ("ghp_example.txt", PREFIX)])
def test_name_restriction_is_explicit(site, name, rule):
    s, fake, post, ref, a, upload = site
    tid = run(post)
    b = output(post, tid, "first:sim", name)
    r = post("/v1/tasks", prompt="fix", output_refs=refs(tid, [b]))
    assert r.status_code == 422 and r.json()["error_code"] == "OUTPUT_REF_NAME", r.text
    assert name not in r.text and b["key"] not in r.text
    assert f"命中「{rule}」规则" in r.json()["error_msg"] and "长度超过" not in r.json()["error_msg"]
    assert s.db.one("SELECT count(*) n FROM tasks")["n"] == 2


@pytest.mark.parametrize("field,value", [("project", "another"), ("client_key_id", "another")])
def test_scope_hides_the_reason(site, field, value):
    """Another project or another dispatcher still learns nothing, not even the name restriction."""
    s, fake, post, ref, a, upload = site
    tid = run(post)
    b = output(post, tid, "first:sim", "secret_scan.txt")
    s.db.run(f"UPDATE tasks SET {field}=? WHERE id=?", value, tid)
    r = post("/v1/tasks", prompt="fix", output_refs=refs(tid, [b]))
    assert r.status_code == 404 and r.json()["error_code"] == "OUTPUT_REF_UNAVAILABLE", r.text


def test_shared_dispatcher_key_on_default(site):
    """A shared ownerless key (the Coordinator shape) on the default project, ten files; another shared key gets 404."""
    s, fake, post, ref, a, upload = site
    client = TestClient(s.app)
    admin = {"Authorization": "Bearer testkey"}
    keys = []
    try:
        for name in ("jianjun", "other"):
            r = client.post("/v1/clients", headers=admin, json=dict(name=name, client="program", project="default"))
            assert r.status_code == 201, r.text
            keys.append({"Authorization": "Bearer " + r.json()["key"]})
        r = client.post("/v1/tasks", headers=keys[0], json=dict(prompt="make files", adapter="codex"))
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        assert post("/w/lease?wait=0", worker_id="first:sim").json()["task"]["id"] == tid
        files = [output(post, tid, "first:sim", f"f{i}.md") for i in range(10)]
        assert post(f"/w/tasks/{tid}/complete", worker_id="first:sim", status="succeeded", result={}).is_success
        r = client.post("/v1/tasks", headers=keys[1], json=dict(prompt="fix", output_refs=refs(tid, files)))
        assert r.status_code == 404 and r.json()["error_code"] == "OUTPUT_REF_UNAVAILABLE", r.text
        r = client.post("/v1/tasks", headers=keys[0], json=dict(prompt="fix", output_refs=refs(tid, files)))
        assert r.status_code == 201, r.text
    finally:
        client.close()
