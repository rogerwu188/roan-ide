"""Try one local dispatch without signing into a model or starting a persistent worker."""
import asyncio
import os
import socket
import tempfile


async def exercise(url):
    import httpx
    from common import config
    from server import app
    from worker.main import Worker

    assert app.db.one("SELECT role FROM members WHERE email=?", "you@example.com")["role"] == "admin"
    assert not app.primary_site() and not app.onboard.allowed_repos()
    print("Admin created")
    auth = {"Authorization": "Bearer " + config.get("AGENT_RUNTIME_API_KEY")}
    worker = Worker()
    worker.host = "demo.local"
    worker.identity = {"name": "Local demo"}
    # Exercise the registration and lease protocol without inspecting accounts or starting an agent.
    worker.adapters = ["codex"]
    try:
        async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=15) as client:
            (await client.get("/admin?key=1")).raise_for_status()
            guides = await client.get("/v1/docs/api/index.json", headers=auth)
            guides.raise_for_status()
            assert len(guides.json()["parts"]) == 3
            await worker.register()
            online = await client.get("/v1/workers", headers=auth)
            online.raise_for_status()
            assert worker.worker_id in online.text
            print("Worker online")
            submit = await client.post("/v1/tasks", headers=auth, json={
                "prompt": "2 + 2", "adapter": "codex", "source": "cli", "created_by": "cli"
            })
            submit.raise_for_status()
            tid = submit.json()["id"]
            print("Queued")
            status, task = await worker.poll_lease()
            assert status == 200 and task and task["id"] == tid
            assert "2 + 2" in task["prompt"]
            print("Leased")
            owner = {k: task[k] for k in ("attempt", "leased_at", "completion_key") if k in task}
            result = await worker.post(f"/w/tasks/{tid}/complete", {
                **owner, "worker_id": worker.worker_id, "status": "succeeded",
                "result": {"final_text": str(2 + 2)}
            })
            result.raise_for_status()
            receipt = await client.get(f"/v1/tasks/{tid}", headers=auth)
            receipt.raise_for_status()
            assert receipt.json()["status"] == "succeeded"
            assert receipt.json()["result"]["final_text"] == "4"
            print("Succeeded: 4")
    finally:
        await worker.http.aclose()


async def demo():
    import uvicorn
    import ar
    from common import config

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        # The local-only exercise has no platform connection or activation.
        os.environ["AGENT_RUNTIME_SITE_MODE"] = "hosted"
        ar.init_env()
        with config.ENV_FILE.open("a") as stream:
            print("AGENT_RUNTIME_INITIAL_ADMINS=you@example.com", "AGENT_RUNTIME_ALLOW_ADMIN_KEY_TASKS=1",
                  "AGENT_RUNTIME_TRUST_MODE=sandbox", "AGENT_RUNTIME_REPOS=", "AGENT_RUNTIME_DEPLOY_KEY_REPOS=",
                  f"AGENT_RUNTIME_SERVER_URL={url}", f"AGENT_RUNTIME_PORT={port}", sep="\n", file=stream)
        config.load_env()
        from server import app

        server = uvicorn.Server(uvicorn.Config(app.app, access_log=False, log_level="warning"))
        app.http_server = server
        server.stopping = asyncio.Event()
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if serving.done():
                    raise RuntimeError("Scheduler did not start")
                await asyncio.sleep(0.05)
            await exercise(url)
        finally:
            server.should_exit = True
            server.stopping.set()
            await serving


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        os.environ.clear()
        os.environ.update(HOME=home, PATH=os.defpath, TMPDIR=home, AGENT_RUNTIME_FETCH_MODELS="0",
                          AGENT_RUNTIME_PROVISION="0", AGENT_RUNTIME_AUTO_UPGRADE="0",
                          AGENT_RUNTIME_CODEX_BIN="/nonexistent/codex", AGENT_RUNTIME_CLAUDE_BIN="/nonexistent/claude")
        asyncio.run(asyncio.wait_for(demo(), 45))
