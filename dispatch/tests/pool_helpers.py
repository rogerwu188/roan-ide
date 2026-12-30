"""inviting needs one machine that has joined the public pool. Tests that invite join a
synthetic one through the real path (one-time code -> /w/enroll -> /w/register), in-process only; nothing is
mocked and no global fixture does it for every test."""


def join_public_worker(c, admin_headers, host="pool-1", name="w", adapters=("codex",)):
    r = c.post("/v1/enroll", headers=admin_headers, json={})
    assert r.status_code == 201, r.text
    body = {"name": name, "host": host}
    joined = c.post("/w/enroll", json=dict(body, code=r.json()["code"]))
    assert joined.is_success, joined.text
    headers = {"Authorization": "Bearer " + joined.json()["worker_token"]}
    assert c.post("/w/register", headers=headers, json=dict(body, adapters=list(adapters))).is_success
    return headers
