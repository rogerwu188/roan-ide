"""Round trips through the actual IDE wire shapes with both v1 archive layouts."""
import gzip
import hashlib
import io
import json
import tarfile

from ide_sharing_helpers import runtime, site  # noqa: F401

PACKAGES = "/v1/skill-packages"
UPLOAD = PACKAGES + "/uploads"
PACKAGE = PACKAGES + "/pkg"
SHARES = "/v1/skill-shares"
TYPE = "application/vnd.roan.skill+tar+gzip"
DESCRIPTION = '</p><script>fetch("/v1/me")</script>'
LOOKUP = PACKAGES + "/by-name/demo"
PRIVATE = PACKAGE + "/versions/v1/download-grants"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def archive(vid="v1", bundle=True, path="SKILL.md", link=False, corrupt=False, package="pkg"):
    text = b"---\nname: demo\n---\nHello\r\n"
    file = dict(path=path, executable=False, classification="text", identitySha256=sha(text.replace(b"\r", b"")))
    digest = sha(encode([file]))
    file.update(size=len(text), sha256=sha(text))
    m = dict(schemaVersion=1, packageId=package, versionId=vid, description=DESCRIPTION,
             createdAt="2026-12-01T00:00:00.123Z")
    if bundle:
        skill = dict(id="s-1", name="demo", digest=digest)
        m.update(bundleName="demo", bundleDigest=sha(encode([skill])),
                 skills=[skill | dict(files=[file], description="summary")])
        entries = [("plugin.json", encode(dict(name="demo", version=vid))),
                   ("dev.roan.skill-sharing/manifest.json", encode(m))]
        prefix = "skills/demo/"
    else:
        m.update(name="demo", packageDigest=digest, files=[file])
        entries = [("manifest.json", encode(m))]
        prefix = "skill/"
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in entries + [(prefix + path, text if not corrupt else b"?" * len(text))]:
            info = tarfile.TarInfo(name)
            if link and name == prefix + path:
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(out.getvalue(), mtime=0)


def begin(site, data, extra=None):
    result = site.c.post(UPLOAD, headers=site.owner | {"Idempotency-Key": sha(data)},
                         json=dict(expectedArchiveSha256=sha(data), expectedCompressedBytes=len(data)) | (extra or {}))
    assert result.status_code == 200, result.text
    return result.json()["upload"]


def send(site, upload, data, fields=None, mime=TYPE):
    policy = upload["policy"]
    return site.c.post(policy["url"], data=fields or policy["fields"],
                       files={"file": ("package.tar.gz", data, mime)})


def finish(site, upload, auth):
    uid = upload["id"]
    return site.c.post(f"{UPLOAD}/{uid}/finalize", headers=auth | {"Idempotency-Key": uid},
                       json={"releaseNotes": "notes"})


def publish(site, data):
    upload = begin(site, data)
    assert begin(site, data) == upload
    assert finish(site, upload, site.owner).status_code == 409
    result = send(site, upload, data)
    assert result.status_code == 204, result.text
    assert finish(site, upload, site.other).status_code == 404
    response = finish(site, upload, site.owner)
    assert response.status_code == 200, response.text
    assert finish(site, upload, site.owner).json() == response.json()
    version = response.json()["version"]
    assert version["archiveSha256"] == sha(data) and version["compressedBytes"] == len(data)
    assert version["packageId"] == "pkg" and version["releaseNotes"] == "notes"
    assert version["packageDigest"] == (version["manifest"].get("packageDigest") or version["manifest"]["bundleDigest"])
    return version


def share(site, pin=None):
    headers = site.owner | {"Idempotency-Key": pin or "latest"}
    body = dict(pinnedVersionId=pin) if pin else {}
    result = site.c.post(PACKAGE + "/shares", headers=headers, json=body)
    assert result.status_code == 200, result.text
    assert site.c.post(PACKAGE + "/shares", headers=headers, json=body).json() == result.json()
    return result.json()["share"]


def test_bundle_install_update_and_revoke(site):
    c, auth = site.c, site.owner
    first = archive()
    v1 = publish(site, first)
    assert c.get(SHARES, headers=auth).json() == {"shares": []}
    assert c.get(LOOKUP, headers=auth).json() == {"package": {"id": "pkg"}}
    assert c.get(PACKAGE, headers=auth).json()["package"]["versions"] == [v1]
    link, fixed = share(site), share(site, "v1")
    public, pinned = [SHARES + "/" + x["id"] for x in (link, fixed)]
    assert c.get(public).json() == {"share": {"id": link["id"], "version": v1}}
    assert len(c.get(SHARES, headers=auth).json()["shares"]) == 2
    page = c.get(link["url"])
    assert page.status_code == 200 and "roan://skills/share/" + link["id"] in page.text
    assert "<script>" not in page.text and "&lt;script&gt;" in page.text and "此内容由用户发布" in page.text
    assert "no-store" in page.headers["cache-control"]
    grants = public + "/download-grants"
    ticket = c.post(grants, json={"installTarget": "remote", "versionId": "v1"}).json()
    url = ticket["grant"]["url"]
    assert ticket["version"] == v1
    download = c.get(url)
    assert download.content == first and download.headers["content-type"] == TYPE
    assert "no-store" in download.headers["cache-control"]
    private = c.post(PRIVATE, headers=auth, json={"installTarget": "local"}).json()["grant"]["url"]
    assert c.get(private).content == first
    v2 = publish(site, archive("v2"))
    assert c.get(public).json()["share"]["version"] == v2
    assert c.get(pinned).json()["share"]["version"] == v1
    assert c.get(url).status_code == 404
    assert c.post(grants, json={"versionId": "v1"}).status_code == 409
    assert c.post(pinned + "/download-grants", json={"versionId": "v2"}).status_code == 409
    latest = c.post(grants, json={}).json()["grant"]["url"]
    assert c.get(latest).content == archive("v2")
    assert c.delete(public, headers=auth).status_code == 204
    assert c.get(public).status_code == c.get(link["url"]).status_code == c.get(latest).status_code == 404
    assert c.post(grants, json={}).status_code == 404
    assert c.get(private).content == first
    package = c.get(PACKAGE, headers=auth).json()["package"]
    assert package["versions"] == [v2, v1] and package["management"]["shares"][0]["pinnedVersionId"] == "v1"
    assert c.delete(PACKAGE, headers=auth).status_code == 204
    for path in (private, pinned, fixed["url"], PACKAGE, LOOKUP):
        assert c.get(path, headers=auth).status_code == 404
    assert c.post(PRIVATE, headers=auth, json={}).status_code == 404
    assert site.s.reap_attachments() == 2


def test_single_skill_permissions_and_expiry(site):
    s, c = site.s, site.c
    data = archive(bundle=False)
    publish(site, data)
    link = share(site)
    public = SHARES + "/" + link["id"]
    for method, path in (("GET", LOOKUP), ("GET", PACKAGE), ("POST", PACKAGE + "/shares"),
                         ("DELETE", PACKAGE), ("POST", PRIVATE), ("DELETE", public)):
        assert c.request(method, path, headers=site.other, json={}).status_code == 404
        assert c.request(method, path, json={}).status_code == 401
    assert c.get(SHARES, headers=site.other).json() == {"shares": []}
    s.db.run("UPDATE ide_links SET expires_at=?", s.now(45))
    grant = c.post(public + "/download-grants", json={}).json()["grant"]["url"]
    assert c.post(public + "/download-grants", json={}).json()["grant"]["url"] == grant
    assert c.get(grant).content == data
    s.db.run("UPDATE ide_grants SET expires_at=?", s.now(-1))
    assert c.get(grant).status_code == 404
    other = c.post(public + "/download-grants", json={}).json()["grant"]["url"]
    s.db.run("UPDATE ide_links SET expires_at=?", s.now(-1))
    assert c.get(link["url"]).status_code == c.get(public).status_code == c.get(other).status_code == 404
    assert c.get(SHARES, headers=site.owner).json() == {"shares": []}
    s.reap_attachments()
    s.db.run("UPDATE attachments SET expires_at=?", s.now(-1))
    assert c.get(LOOKUP, headers=site.owner).status_code == 404
    assert c.get(PACKAGE, headers=site.owner).status_code == 404
    assert c.post(PRIVATE, headers=site.owner, json={}).status_code == 404


def test_upload_validation(site):
    s, c = site.s, site.c
    data = archive()
    body = dict(expectedArchiveSha256=sha(data), expectedCompressedBytes=40 * 1024**2 + 1)
    assert c.post(UPLOAD, json=body).status_code == 401
    assert c.post(UPLOAD, headers=site.owner, json=body).status_code == 413
    upload = begin(site, data)
    assert send(site, upload, data, {"token": "wrong"}).status_code == 403
    assert send(site, upload, data, mime="text/html").status_code == 415
    assert send(site, upload, data + b"xx").status_code == 413
    assert send(site, upload, b"x" * len(data)).json()["code"] == "archive_mismatch"
    s.db.run("UPDATE ide_uploads SET expires_at=?", s.now(-1))
    assert send(site, upload, data).status_code == finish(site, upload, site.owner).status_code == 410
    for invalid in (b"<script>bad()</script>", archive(path="../SKILL.md"), archive(link=True),
                    archive(corrupt=True), archive()[:-4]):
        r = send(site, begin(site, invalid), invalid)
        assert r.status_code == 422 and r.json()["code"] == "invalid_skill_package"
    assert not s.db.one("SELECT 1 FROM attachments")
    publish(site, data)
    taken = archive(package="other")
    upload = begin(site, taken)
    assert send(site, upload, taken).status_code == 204
    assert finish(site, upload, site.owner).json()["code"] == "skill_package_name_taken"
