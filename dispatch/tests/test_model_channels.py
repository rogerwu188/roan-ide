"""Local-only model registry, discovery and isolation checks."""
import base64
import json
import socket

import httpx
import pytest

from test_media1 import ADMIN, KEY, PNG, add_provider, drive, member, rt  # noqa: F401


def test_provider_recognizes_vendors_without_disclosing_the_relay():
    from server.model_channels import provider
    for vendor, label in {"azure": "Azure", "bedrock": "AWS Bedrock", "anthropic": "Anthropic",
                          "openai": "OpenAI", "google": "Google"}.items():
        assert provider({"vendor": vendor, "base_url": "https://api.example.com/v1"}) == label
    for host in ("relay.example.com", "api.relay.example.com"):
        assert provider({"vendor": "relay", "base_url": "https://" + host + ":8080/v1"}) == "TeamRelay"
    assert provider({"vendor": "relay", "base_url": "https://key@relay.example.com.example:443/v1?x=1"}) == ""
    assert provider({"vendor": "azure", "base_url": "https://relay.example.com/v1"}) == "TeamRelay"
    assert provider({"vendor": "relay", "base_url": ""}) == ""


def test_migrate_and_use_media_unchanged(rt):
    from server import model_channels as registry
    s, m = rt.s, rt.m
    # Reconstruct the pre-migration schema in this test's empty, disposable DB.
    s.db.run("DROP TABLE media_providers")
    s.db.conn.executescript(m.SCHEMA)
    before = add_provider(rt)
    pid = before["id"]
    encrypted = s.db.one("SELECT * FROM media_providers WHERE id=?", pid)
    registry.init(s.db)
    registry.init(s.db)
    assert m.provider_view(m.providers()[0]) == m.provider_view(encrypted)
    assert registry.channels("claude") == registry.channels("gpt") == []
    for kind in ("image", "video"):
        assert registry.channels(kind) == [dict(id=pid, name=before["name"], vendor="relay", region="",
                                                base_url=rt.up.url, daily_limit_usd=None, model_map={},
                                                default_model=before["effective_" + kind],
                                                ids=json.loads(m.providers()[0]["models"])[kind])]
        rt.up.plans[before["effective_" + kind]] = ([2], "video" if kind == "video" else "url")
        response = rt.c.post("/v1/media/" + kind, headers=ADMIN, json={"prompt": "test"})
        assert response.status_code == 201
        assert drive(rt, response.json()["task_id"]) == "succeeded"
        status = json.loads(m.providers()[0]["last_status"])
        assert status["kind"] == kind and status["ok"]
    row = m.providers()[0]
    assert row["key_ct"] == encrypted["key_ct"] and row["key_nonce"] == encrypted["key_nonce"]
    assert registry.secret(pid) == KEY
    registry.mark(pid, "image", False, "upstream " + KEY)
    assert KEY not in m.providers()[0]["last_status"]


def test_order_switches_and_media_aliases(rt):
    from server import model_channels as registry
    one, two = (add_provider(rt, name=name)["id"] for name in ("A", "B"))
    cfg = {"image": {"enabled": True, "model_map": {"sketch": "nano-banana-pro"}}}
    rt.s.db.run("UPDATE media_providers SET serves=?,default_image='sketch' WHERE id=?", json.dumps(cfg), one)
    assert [p["id"] for p in registry.channels("video")] == [two]
    assert rt.m.pick("video", None)[0]["id"] == two
    assert rt.m.pick("image", None)[1] == rt.m.pick("image", "sketch")[1] == "nano-banana-pro"
    rt.m._reorder(two, 0)
    assert [p["id"] for p in registry.channels("image")] == [two, one]
    rt.s.db.run("UPDATE media_providers SET enabled=0 WHERE id=?", two)
    assert registry.channels("video") == [] and not rt.m.catalog()["video"]
    assert rt.m.pick("image", None)[0]["id"] == one


PATH = "/v1/model-channels"
CANVAS = "amazon.nova-canvas-v1:0"


@pytest.fixture
def upstream(rt, monkeypatch):
    """In-process transport, including the public AWS endpoints. No DNS or network traffic."""
    requests = []
    data = {"relay": [{"id": "claude-test"}, {"id": "gpt-test"}, {"id": "gpt-image-test"},
                      {"id": "sora-test"}, {"id": "unknown"}, {"id": "gpt-" + KEY}],
            "openai": [{"id": "gpt-4o"}, {"id": "gpt-image-1"}, {"id": "whisper-1"}],
            "anthropic": [{"id": "claude-a"}],
            "bedrock": [{"modelId": "anthropic.claude-a", "outputModalities": ["TEXT"]},
                        {"modelId": "openai.gpt-oss-20b", "outputModalities": ["TEXT"]},
                        {"modelId": CANVAS, "outputModalities": ["IMAGE"]},
                        {"modelId": "example.image", "outputModalities": ["TEXT"]},
                        {"modelId": "amazon.nova-reel-v1:1", "outputModalities": ["VIDEO"]}]}

    def handle(req):
        path, host = req.url.path, req.url.host
        requests.append((req.method, host, path))
        if host == "api.anthropic.com":
            if (req.headers.get("x-api-key") != KEY or req.headers.get("anthropic-version") != "2023-06-01"
                    or "authorization" in req.headers):
                return httpx.Response(401)
            if "after_id" in req.url.params:
                assert req.url.params["after_id"] == "claude-a"
                return httpx.Response(200, json={"data": [{"id": "claude-b"}]})
            return httpx.Response(200, json={"data": data["anthropic"], "has_more": True, "last_id": "claude-a"})
        if req.headers.get("authorization") != "Bearer " + KEY:
            return httpx.Response(401, json={"error": {"message": str(req.headers.get("authorization"))}})
        if host == "bedrock.us-east-1.amazonaws.com":
            assert path == "/foundation-models"
            return httpx.Response(200, json={"modelSummaries": data["bedrock"]})
        if host == "bedrock-runtime.us-east-1.amazonaws.com":
            assert path == "/model/" + CANVAS + "/invoke"
            body = json.loads(req.content)
            assert body["taskType"] == "TEXT_IMAGE" and body["textToImageParams"]["text"] == "water"
            return httpx.Response(200, json={"images": [base64.b64encode(PNG).decode()]})
        if path == "/v1/models/availability":
            return httpx.Response(200, json={})
        if path == "/v1/models":
            if host == "invalid.example":
                return httpx.Response(200, json={"error": KEY})
            return httpx.Response(200, json={"data": data["openai" if host == "api.openai.com" else "relay"]})
        return httpx.Response(404)

    monkeypatch.setattr(rt.m, "client", lambda *a: httpx.Client(transport=httpx.MockTransport(handle)))
    resolve = socket.getaddrinfo

    def public_dns(host, *args, **kwargs):
        if host in ("127.0.0.1", "localhost"):
            return resolve(host, *args, **kwargs)  # the local fake S3
        return [(2, 1, 6, "", ("1.1.1.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", public_dns)
    return requests


@pytest.mark.parametrize("vendor,host,counts", [
    ("relay", "relay.example", [1, 1, 0, 1, 1]),
    ("bedrock", "bedrock.us-east-1.amazonaws.com", [1, 1, 0, 1, 1]),
    ("anthropic", "api.anthropic.com", [2, 0, 0, 0, 0]),
    ("openai", "api.openai.com", [0, 1, 0, 1, 0]),
])
def test_discovery_and_save(rt, upstream, caplog, vendor, host, counts):
    from server import model_channels as registry
    body = {"vendor": vendor, "api_key": KEY, "name": "example"}
    if vendor == "relay":
        body["base_url"] = "relay.example/v1"
    if vendor == "bedrock":
        body["region"] = "us-east-1"
    r = rt.c.post(PATH + "/test", headers=ADMIN, json=body)
    assert r.status_code == 200 and KEY not in r.text
    assert list(r.json()["counts"].values()) == counts
    assert upstream[0] == ("GET", host, "/foundation-models" if vendor == "bedrock" else "/v1/models")
    assert all(x[0] == "GET" or x[2] in ("/v1/responses", "/v1/chat/completions") for x in upstream)   # the POST is empty
    assert not rt.m.providers()
    if counts[3]:
        body["serves"] = {"image": {"enabled": True}}
    r = rt.c.post(PATH, headers=ADMIN, json=body)
    assert r.status_code == 201 and KEY not in r.text
    cid = r.json()["id"]
    assert registry.secret(cid) == KEY
    assert not registry.channels("claude") and not registry.channels("gpt")
    listing = rt.c.get(PATH, headers=ADMIN)
    assert KEY not in listing.text and "key_ct" not in listing.text and KEY not in caplog.text
    if vendor == "bedrock":
        assert r.json()["supported"]["video"] == []
        assert registry.channels("image")[0]["base_url"] == "https://bedrock-runtime.us-east-1.amazonaws.com"
        assert rt.c.put(PATH + "/" + cid, json={"serves": {"video": {"enabled": True}}}, headers=ADMIN).status_code == 400
        task = rt.c.post("/v1/media/image", headers=ADMIN, json={"prompt": "water"}).json()
        assert drive(rt, task["task_id"]) == "succeeded"
        assert rt.m.catalog()["video"] == []


def test_access_validation_and_key_isolation(rt, upstream, caplog, monkeypatch):
    mem = member(rt.s, rt.c, "member@example.org")
    body = dict(vendor="relay", name="relay", api_key=KEY, base_url="relay.example")
    for method, suffix in (("GET", ""), ("POST", ""), ("POST", "/test"), ("PUT", "/id"), ("DELETE", "/id")):
        assert rt.c.request(method, PATH + suffix, headers=mem, json=body).status_code == 403
    for url in (PATH, PATH + "/test", "/v1/media/providers"):
        r = rt.c.post(url, headers=ADMIN, json=body | {"api_key": [KEY]})
        assert r.status_code == 422 and KEY not in r.text
    monkeypatch.setattr(rt.m, "TRUST_ENV", True)
    for address in ("127.0.0.1", "localhost", "10.0.0.2", "192.168.1.20", "169.254.169.254", "127.1",
                    "http://relay.example", "https://u:p@relay.example", "[::1]", "x.local"):
        assert rt.c.post(PATH + "/test", headers=ADMIN, json=body | {"base_url": address}).status_code == 400
    with monkeypatch.context() as mp:
        mp.setattr(socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("172.16.0.1", 443))])
        assert rt.c.post(PATH, headers=ADMIN, json=body).status_code == 400
    assert not upstream
    r = rt.c.post(PATH + "/test", headers=ADMIN, json=body | {"api_key": KEY + "x"})
    assert not r.json()["ok"] and KEY not in r.text and KEY not in caplog.text
    assert not rt.c.post(PATH + "/test", headers=ADMIN, json=body | {"base_url": "invalid.example"}).json()["ok"]
    for change in ({"base_url": ""}, {"region": "", "vendor": "bedrock"}, {"daily_limit_usd": -1}):
        assert rt.c.post(PATH, headers=ADMIN, json=body | change).status_code in (400, 422)
    cid = rt.c.post(PATH, headers=ADMIN, json=body).json()["id"]
    upstream.clear()
    for endpoint, field in ((PATH, "channel_id"), ("/v1/media/providers", "provider_id")):
        edit = {"base_url": "different.example"}
        assert rt.c.post(endpoint + "/test", headers=ADMIN, json=edit | {field: cid}).status_code == 400
        assert rt.c.put(endpoint + "/" + cid, headers=ADMIN, json=edit).status_code == 400
    assert not upstream


def test_gateway_controls(rt, upstream, monkeypatch):
    from server import model_channels as registry
    body = dict(vendor="relay", name="relay", api_key=KEY, base_url="relay.example", daily_limit_usd=18.25)
    cid = rt.c.post(PATH, headers=ADMIN, json=body).json()["id"]
    route = PATH + "/" + cid
    text = {"enabled": True, "model_map": {"local": "claude-test"}, "default_model": "claude-test"}
    edit = {"serves": {"claude": text}}
    monkeypatch.setattr(registry, "gateway_available", lambda: False)
    assert rt.c.put(route, headers=ADMIN, json=edit).status_code == 409
    monkeypatch.setattr(registry, "gateway_available", lambda: True)
    assert rt.c.put(route, headers=ADMIN, json=edit).status_code == 200
    assert registry.channels("claude") == [dict(id=cid, name="relay", vendor="relay", base_url="https://relay.example",
                                                region="", daily_limit_usd=18.25, default_model="claude-test",
                                                model_map={"local": "claude-test"}, ids=["claude-test"])]
    assert not registry.channels("gpt") and not rt.m.catalog()["configured"]
    assert rt.c.put(route, headers=ADMIN, json={"enabled": False, "daily_limit_usd": None}).is_success
    assert not registry.channels("claude")
    assert rt.c.delete(route, headers=ADMIN).is_success and not rt.m.providers()


def test_relay_protocols_and_modality_override(monkeypatch):
    from server import model_channels as registry
    from server import media
    models = registry._models([
        {"id": "claude-wrong", "type": "llm", "supported_protocols": ["google-generative-ai"]},
        {"id": "claude-ok", "type": "llm", "supported_protocols": ["anthropic-messages"]},
        {"id": "text-only-image", "type": "llm"},
        {"id": "gpt-image-lab", "type": "media", "supported_protocols": ["openai-images"]},
        {"id": "gpt-image-other", "type": "media", "supported_protocols": []},
        {"id": "sora-lab", "type": "media", "supported_protocols": ["team-task"]},
    ], "relay", KEY)
    assert models["claude"] == ["claude-ok"] and not models["gpt"]
    assert models["image"] == ["gpt-image-lab"] and models["video"] == ["sora-lab"]
    row = dict(models=json.dumps(models), protocol="async_task",
               media_config={"image": {"model_map": {"sketch": "gpt-image-lab"}}, "video": {"model_map": {}}})
    assert media._selected(row, "image", "sketch")[0]["protocol"] == "openai_images"
    assert media._selected(row, "video", "sora-lab")[0]["protocol"] == "async_task"


def test_spend_requires_usd_and_gateway_is_detected(monkeypatch):
    import sys
    from types import SimpleNamespace
    from server import model_channels as registry
    jobs = [dict(provider_id=i,billing=json.dumps(b)) for i,b in (
        ("one", {"currency": "USD", "cost": 2.75}), ("one", {"billing": {"amount_usd": 1.5}}),
        ("two", {"cost": 10}), ("two", {"usage": {"cost_usd": 1.0}}), ("three", {"credits": 100}))]
    db = SimpleNamespace(all=lambda *a: jobs)
    monkeypatch.setattr(registry.media, "_S", SimpleNamespace(db=db))
    assert registry._today() == {"one": 4.25, "two": None, "three": None}
    monkeypatch.setitem(sys.modules, "server.model_gateway", SimpleNamespace())
    assert registry.gateway_available()
