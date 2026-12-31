"""Common refusal behavior, including endpoints that accept no body."""
import pytest

from ide_sharing_helpers import runtime, site  # noqa: F401
from test_ide_artifacts import DATA, URL
from test_ide_skills import LOOKUP, PACKAGE, PRIVATE, SHARES, UPLOAD, archive, begin, publish, share

ADMIN = "/v1/admin/ide-shares"
ATTACK = "<script>fetch('/v1/me')</script>"


def test_route_boundaries(site):
    s, c, owner = site.s, site.c, site.owner
    artifact = c.post(URL, json=DATA | dict(public=True, content=ATTACK), headers=owner).json()
    path = URL + "/" + artifact["artifact"]["slug"]
    publish(site, archive())
    upload = begin(site, archive("next"))
    commit = UPLOAD + "/" + upload["id"] + "/finalize"
    link = share(site)
    public = SHARES + "/" + link["id"]
    grants = public + "/download-grants"
    ticket = c.post(grants, json={}).json()["grant"]["url"]
    protected = [
        ("GET", URL), ("POST", URL), ("GET", path), ("PUT", path), ("PATCH", path), ("DELETE", path),
        ("POST", UPLOAD), ("POST", commit), ("GET", LOOKUP), ("GET", PACKAGE), ("POST", PACKAGE + "/shares"),
        ("GET", SHARES), ("POST", PRIVATE), ("DELETE", public), ("DELETE", PACKAGE),
    ]
    anonymous = [("GET", artifact["shareUrl"]), ("GET", public), ("GET", link["url"]),
                 ("POST", grants), ("GET", ticket)]
    administrative = [("GET", ADMIN), ("DELETE", ADMIN + "/" + link["id"])]
    for method, target in protected + anonymous + administrative:
        headers = site.admin if (method, target) in administrative else owner
        response = c.request(method, target, headers=headers | {"Content-Length": str(12 << 20)}, json={})
        assert response.status_code == 413, (target, response.text)
        assert response.json()["code"] == "request_too_large"
        if method in ("POST", "PUT", "PATCH"):
            response = c.request(method, target, headers=headers | {"Content-Type": "text/html"}, content=ATTACK)
            assert response.status_code == 415 and ATTACK not in response.text
        else:
            if method == "DELETE":
                target = target.rsplit("/", 1)[0] + "/unknown"
            response = c.request(method, target + "?test=" + ATTACK, headers=headers)
            assert response.status_code == (404 if method == "DELETE" else 200)
            assert response.headers["x-content-type-options"] == "nosniff"
            assert "no-store" in response.headers["cache-control"]
            if "text/html" in response.headers["content-type"]:
                assert ATTACK not in response.text and "default-src 'none'" in response.headers["content-security-policy"]
    for method, target in protected + administrative:
        assert c.request(method, target, json={}).status_code == 401
    for target in ("/a/wrong", "/skills/share/wrong", SHARES + "/wrong", "/v1/skill-downloads/wrong"):
        assert c.get(target).status_code == 404
    assert c.post(SHARES + "/wrong/download-grants", json={}).status_code == 404
    assert c.post(UPLOAD + "/wrong/file").status_code == 404
    s.db.run("UPDATE client_keys SET revoked_at=?", s.now())
    s.db.run("UPDATE sessions_web SET expires_at=?", s.now(-1))
    for method, target in protected + administrative:
        auth = site.admin if (method, target) in administrative else owner
        assert c.request(method, target, headers=auth, json={}).status_code == 401
    s.db.run("UPDATE ide_links SET expires_at=?", s.now(-1))
    for method, target in anonymous:
        assert c.request(method, target, json={}).status_code == 404


def test_no_other_attachment_access_or_reuse_of_membership(site):
    s, c = site.s, site.c
    result = c.post(URL, headers=site.owner, json=DATA | dict(public=True)).json()
    aid = s.db.one("SELECT aid FROM ide_artifacts")["aid"]
    assert c.delete("/v1/attachments/" + aid, headers=site.owner).status_code == 409
    assert c.post("/v1/attachments/" + aid + "/complete", headers=site.other, json={}).status_code == 404
    with pytest.raises(s.HTTPException):
        s.claim_draft([aid])
    with pytest.raises(s.HTTPException):
        s.media._ref_images([aid], {})
    s.db.run("DELETE FROM members WHERE email='member@example.org'")
    assert c.get(result["shareUrl"]).status_code == 404
    s.reap_attachments()
    assert s.db.one("SELECT revoked_at FROM ide_links")["revoked_at"]
    s.db.run("INSERT INTO members(project,email,role,created_at) VALUES(?,?,?,?)",
             s.project(), "member@example.org", "member", s.now())
    assert c.get(URL, headers=site.owner).status_code in (401, 403)
    assert c.get(result["shareUrl"]).status_code == 404
