"""The real server for tests/test_uplink_crash.py: a process of its own that is killed (SIGKILL) at a chosen moment.

python uplink_crash_server.py DATABASE DAY. Each line on stdin, `<moment> <n> <skip>`, starts one more server (a fork: the modules
are loaded once) on the same port; its end is reported on stdout. Every one opens the database anew, as after a crash."""
import os
import random
import signal
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]


def die():
    os.kill(os.getpid(), signal.SIGKILL)
    time.sleep(60)


def arm(app, uplink, moment, n, skip):
    """After `skip` writes of output the next one does not get past `moment`."""
    raw, off_loop, state = app.db.conn._c, uplink.off_loop, dict(on=False, left=n, skip=skip)

    def trace(sql):
        if not state["on"]:
            return
        word = sql.lstrip()[:6].upper()
        if moment == "writing" and word in ("INSERT", "UPDATE"):
            state["left"] -= 1
            if state["left"] <= 0:
                die()
        elif word == "COMMIT" and moment in ("writing", "before commit"):       # writing: fewer statements than n
            die()
        elif word == "COMMIT" and moment == "in commit":
            threading.Thread(target=lambda: (time.sleep(random.random() ** 2 * .002), die())).start()

    async def watched(call, *args):
        if state["skip"]:
            state["skip"] -= 1
            return await off_loop(call, *args)

        def run():
            if moment == "taken from the queue":
                die()
            state["on"] = True
            result = call(*args)
            state["on"] = False
            if moment in ("committed", "in commit"):
                die()
            return result
        if moment == "received":
            die()
        if moment == "queued":
            uplink._WRITES.submit(time.sleep, 30)
            threading.Timer(.002, die).start()
        result = await off_loop(run)
        if moment == "before the answer":
            die()
        return result

    raw.set_trace_callback(trace)
    uplink.off_loop = watched


def serve(sock, path, moment, n, skip):
    import uvicorn
    from server import app, uplink
    app.db = app.DB(path)
    random.seed(os.urandom(8))
    if moment not in ("never", "answered"):
        arm(app, uplink, moment, n, skip)
    uvicorn.Server(uvicorn.Config(app.app, lifespan="off", log_level="error")).run(sockets=[sock])


def main(path, day):
    from server import app, official_prices
    app.now = lambda offset=0: day + "T01:00:00.000000Z"
    official_prices._today = lambda: day

    async def allowed(*args):
        pass
    app.app.dependency_overrides[app.worker_auth] = lambda: None
    app.worker_auth = allowed
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    print(sock.getsockname()[1], flush=True)
    for line in sys.stdin:
        moment, n, skip = line.strip().rsplit(" ", 2)
        pid = os.fork()
        if not pid:
            try:
                serve(sock, path, moment, int(n), int(skip))
            finally:
                os._exit(3)
        print(pid, flush=True)
        _, status = os.waitpid(pid, 0)
        print("killed" if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL else status, flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
