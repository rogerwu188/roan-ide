import base64
import re

from ide_sharing_helpers import runtime, site  # noqa: F401

URL = "/v1/artifacts"
DATA = dict(contentType="text/html", fileName="demo.html", content="<p>Hello</p>")


def test_ownership_updates_and_replay(site, monkeypatch):
    s, c, auth = site.s, site.c, site.owner
    headers = auth | {"Idempotency-Key": "123"}
    first = c.post(URL, headers=headers, json=DATA)
    assert first.status_code == 201, first.text
    entry = first.json()
    slug = entry["artifact"]["slug"]
    path = URL + "/" + slug
    assert entry["shareUrl"] == "" and c.get("/a/" + slug).status_code == 404
    assert c.post(URL, headers=headers, json=DATA).json() == entry
    assert c.post(URL, headers=headers, json=DATA | dict(title="new")).status_code == 409
    assert c.get(path, headers=site.again()).json()["content"] == DATA["content"]
    assert c.get(URL, headers=site.other).json() == {"artifacts": []}
    edit = {"X-Roan-Edit-Token": entry["editToken"]}
    for method, data in (("GET", None), ("PUT", DATA), ("PATCH", {"public": True}), ("DELETE", None)):
        response = c.request(method, path, headers=site.other | edit, json=data)
        assert response.status_code == 404 and response.json()["code"] == "artifact_not_found"
    for h in (auth, auth | {"X-Roan-Edit-Token": "bad"}):
        assert c.put(path, headers=h, json=DATA).status_code == 403
    name = c.patch(path, headers=auth, json={"title": "Document"}).json()
    assert name["artifact"]["title"] == "Document" and name["shareUrl"] == ""
    page = c.patch(path, headers=auth, json=dict(public=True)).json()["shareUrl"]
    assert page.startswith("https://example.org/a/") and slug not in page
    assert c.get(page).status_code == 200
    new = DATA | dict(contentType="text/markdown", content="# Hi\n<script>bad()</script>")
    result = c.put(path, headers=auth | edit, json=new).json()
    assert result["shareUrl"] == page and result["artifact"]["title"] == "Document"
    assert result["artifact"]["byteSize"] == len(new["content"])
    text = c.get(page + "?embed=1").text
    raw = base64.b64decode(re.search('base64,([^"]+)', text)[1])
    assert b"<h1>Hi</h1>" in raw and b"<script>" not in raw
    assert c.patch(path, headers=auth, json=dict(public=False)).json()["shareUrl"] == ""
    assert c.get(page).status_code == 404
    second = c.patch(path, headers=auth, json=dict(public=True)).json()["shareUrl"]
    assert second != page and c.get(page).status_code == 404
    assert c.delete(path, headers=auth).status_code == 204
    assert c.get(second).status_code == 404
    assert c.delete(path, headers=auth | edit).json()["code"] == "artifact_not_found"
    assert c.get(URL, headers=auth).json() == {"artifacts": []}
    assert s.reap_attachments() == 2


def test_public_sandbox_expiry_and_cursor(site, monkeypatch):
    s, c, auth = site.s, site.c, site.owner
    monkeypatch.setattr(s.ide_artifacts, "PAGE", 1)
    attack = """</iframe><script>fetch('/v1/me')</script><form action='/admin'></form><img src='/v1/tasks'>"""
    data = DATA | dict(content=attack, title='"><img src=x>', public=True, expiresAt=s.now(120))
    created = c.post(URL, headers=auth, json=data).json()
    page = created["shareUrl"]
    response = c.get(page, headers=site.admin)
    assert response.status_code == 200 and "此内容由用户发布" in response.text
    assert "<iframe sandbox" in response.text and "<script>" not in response.text and "<img" not in response.text
    assert "no-store" in response.headers["cache-control"]
    policy = response.headers["content-security-policy"]
    assert all(word in policy for word in ("sandbox;", "default-src 'none'", "connect-src 'none'", "form-action 'none'"))
    assert "allow-" not in policy and "set-cookie" not in response.headers
    c.post(URL, headers=auth, json=DATA)
    p1 = c.get(URL, headers=auth).json()
    p2 = c.get(URL, headers=auth, params={"cursor": p1["nextCursor"]}).json()
    assert len(p1["artifacts"]) == 1 and p2 == {"artifacts": [{k: v for k, v in created.items() if k != "editToken"}]}
    assert c.get(URL + "?cursor=bad", headers=auth).status_code == 400
    s.db.run("UPDATE ide_links SET expires_at=?", s.now(-1))
    assert c.get(page).status_code == 404
    s.reap_attachments()
    s.db.run("UPDATE attachments SET expires_at=?", s.now(-1))
    assert c.get(URL, headers=auth).json()["artifacts"] == []
    assert s.reap_attachments() == 2


def test_validation_and_credential_lifetime(site):
    s, c, auth = site.s, site.c, site.owner
    for data, status in (({"contentType": "image/svg+xml"}, 415), ({"fileName": "../a"}, 400),
                         ({"content": "x" * (10 * 1024**2 + 1)}, 413), ({"public": "true"}, 400),
                         ({"expiresAt": s.now(-1), "public": True}, 400)):
        assert c.post(URL, headers=auth, json=DATA | data).status_code == status
    for headers in ({}, site.web, {"Authorization": "Bearer local-std48"}):
        assert c.post(URL, headers=headers, json=DATA).status_code in (401, 403)
    assert c.post(URL, headers=auth, json=DATA | dict(content="x" * (11 * 1024**2))).status_code == 413
    s.db.run("UPDATE client_keys SET revoked_at=?", s.now())
    assert c.get(URL, headers=auth).json()["code"] == "unauthorized"
    assert not s.db.one("SELECT 1 FROM attachments")
