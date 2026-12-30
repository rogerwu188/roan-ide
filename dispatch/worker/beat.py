"""Last-resort lease heartbeat. Run directly with python -I -S, once per worker generation.

Only stdin owns this process. In particular the reader never waits for DNS, TLS
or the response, so losing the writer also ends an in-flight attempt.
"""
import json
import os
import select
import sys
import time

SILENCE = 30
INTERVAL = 15
TIMEOUT = 10


def memory():
    """Diagnostic only. Admission remains the worker's decision."""
    try:
        if sys.platform == "darwin":
            import ctypes as c
            read = c.CDLL(None).sysctlbyname

            def value(key, buf):
                size = c.c_size_t(c.sizeof(buf))
                if read(key, c.byref(buf), c.byref(size), None, 0):
                    raise OSError
                return buf

            level = value(b"kern.memorystatus_vm_pressure_level", c.c_int()).value
            # xsw_usage starts with total, available, used (uint64 bytes).
            swap = value(b"vm.swapusage", (c.c_uint64 * 4)())[2]
            return {2: "warn", 4: "critical"}.get(level, "ok"), swap >> 20
        with open("/proc/meminfo") as f:
            kb = {k: int(v.split()[0]) for k, _, v in (line.partition(":") for line in f)}
        free, total = kb["MemAvailable"], kb["MemTotal"]
        level = ("critical" if free < max(500 * 1024, total // 10) else
                 "warn" if free < max(1000 * 1024, total // 5) else "ok")
        return level, (kb["SwapTotal"] - kb["SwapFree"]) // 1024
    except (OSError, ValueError, KeyError, AttributeError):
        return "ok", 0


class Destination:
    """One origin (or proxy) per process. Bound DNS even if libc never returns."""
    lookup = None
    last_ip = None
    context = None

    def dial(self, address, timeout, source_address=None):
        import socket
        import threading
        host, port = address
        deadline = time.monotonic() + timeout
        ips = []

        def resolve():
            try:
                for *_, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
                    ips.append(sockaddr[0])
            except OSError:
                pass

        if not self.lookup or not self.lookup.is_alive():
            self.lookup = threading.Thread(target=resolve, daemon=True)
            self.lookup.start()
            self.lookup.join(min(3, timeout))
        if not ips and self.last_ip:
            ips.append(self.last_ip)
        for ip in ips:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            sock = socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET)
            try:
                sock.settimeout(left)
                sock.connect((ip, port))
                return sock
            except OSError:
                sock.close()
        raise OSError("unreachable")


def through_tls_proxy(sock, context, hostname):
    """TLS to the site inside an already encrypted CONNECT tunnel. Wrapping
    the proxy socket's file descriptor again would lose the outer TLS."""
    import io
    import ssl
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    inner = context.wrap_bio(incoming, outgoing, server_hostname=hostname)

    def transfer(call, *args):
        while True:
            try:
                return call(*args)
            except ssl.SSLWantReadError:
                pass
            finally:
                if outgoing.pending:
                    sock.sendall(outgoing.read())
            data = sock.recv(16384)
            if not data:
                raise OSError
            incoming.write(data)

    class Tunnel(io.RawIOBase):
        shutdown, settimeout, getpeername = sock.shutdown, sock.settimeout, sock.getpeername

        def readable(self):
            return True

        def readinto(self, buf):
            return transfer(inner.read, len(buf), buf)

        def makefile(self, mode):
            return io.BufferedReader(self)

        def sendall(self, data):
            while data:
                data = data[transfer(inner.write, data):]

        def close(self):
            sock.close()
            super().close()

    transfer(inner.do_handshake)
    return Tunnel()


def connect(state, destination):
    import http.client
    import ssl
    from urllib.parse import urlsplit, unquote

    url = state["url"] + "/w/heartbeat"
    site = urlsplit(url)
    proxy = state.get("proxy")
    target = urlsplit(proxy if "://" in proxy else "http://" + proxy) if proxy else site
    tls = site.scheme == "https"
    if target.scheme not in ("http", "https"):
        raise ValueError  # never silently bypass an unsupported proxy
    port = target.port or (443 if target.scheme == "https" else 80)
    if tls or target.scheme == "https":
        if destination.context is None:
            destination.context = ssl.create_default_context(cafile=state.get("cafile"), capath=state.get("capath"))
        context = destination.context
        if proxy and tls and target.scheme == "https":
            class NestedTLS(http.client.HTTPConnection):
                default_port = 443

                def connect(self):
                    def dial(*args):
                        return context.wrap_socket(destination.dial(*args), server_hostname=target.hostname)
                    self._create_connection = dial
                    super().connect()
                    self.sock = through_tls_proxy(self.sock, context, site.hostname)

            conn = NestedTLS(target.hostname, port, timeout=TIMEOUT)
        else:
            conn = http.client.HTTPSConnection(target.hostname, port, timeout=TIMEOUT, context=context)
    else:
        conn = http.client.HTTPConnection(target.hostname, port, timeout=TIMEOUT)
    path = site.path
    headers = {"Content-Type": "application/json", "Connection": "close"}
    if proxy:
        auth = {}
        if target.username is not None:
            import base64
            raw = unquote(target.username) + ":" + unquote(target.password or "")
            auth["Proxy-Authorization"] = "Basic " + base64.b64encode(raw.encode()).decode()
        if tls:
            conn.set_tunnel(site.hostname, site.port or 443, headers=auth)
        else:
            path = url
            headers.update(auth)

    # Only the TCP destination changes. HTTPSConnection retains the original
    # hostname for the HTTP Host header, certificate verification and SNI.
    if not destination.last_ip and not proxy:
        destination.last_ip = state.get("peer")
    conn._create_connection = destination.dial
    return conn, path, headers


class Attempt:
    def __init__(self, state, token, stall, destination):
        self.deadline = time.monotonic() + TIMEOUT
        self.conn = None
        self.blocked = False
        self.cancelled = False
        self.done = False
        self.args = state, token, stall, destination

    def cancel(self):
        self.cancelled = True
        sock = self.conn and self.conn.sock
        if sock:
            try:
                sock.shutdown(2)
            except OSError:
                pass

    def send(self):
        state, token, stall, destination = self.args
        try:
            level, swap = memory()
            body = {"worker_id": state["worker_id"], "retrying": state["retrying"],
                    "beat": {"stall_s": int(stall), "mem_level": level, "swap_mb": swap}}
            if state.get("generation"):
                body["code_generation"] = state["generation"]
            if not state["active"]:
                body["draining"] = True
            self.conn, path, headers = connect(state, destination)
            if self.cancelled:
                return
            self.conn.connect()
            ip = self.conn.sock.getpeername()[0]
            left = self.deadline - time.monotonic()
            if self.cancelled or left <= 0:
                return
            self.conn.sock.settimeout(left)
            headers["Authorization"] = "Bearer " + token
            self.conn.request("POST", path, json.dumps(body).encode(), headers)
            with self.conn.getresponse() as reply:
                self.blocked = reply.status in (401, 403, 404)
                if reply.status == 200:
                    destination.last_ip = ip
        except Exception:
            pass  # No exception text, headers or other credential-bearing data on stderr.
        finally:
            if self.conn:
                self.conn.close()
            self.done = True


def main():
    state = attempt = token = route = None
    destination = Destination()
    pending = b""
    next_send = 0
    blocked = False
    while True:
        now = time.monotonic()
        if attempt and now >= attempt.deadline and not attempt.done and not attempt.cancelled:
            attempt.cancel()
        due = None
        if state and not blocked and (state["active"] or state["retrying"]):
            # An inactive generation normally sends no heartbeat. Only take
            # over its leases if the pipe itself stalled or renewals failed.
            age = state["age_s"] if state["active"] or state.get("retry_failed") else 0
            due = max(next_send, state["at"] + SILENCE - age)
        wake = due
        if attempt and not attempt.done and not attempt.cancelled:
            wake = min(due or attempt.deadline, attempt.deadline)
        if select.select([0], [], [], None if wake is None else max(0, wake - now))[0]:
            chunk = os.read(0, 65536)
            if not chunk:
                os._exit(0)
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()
            for line in lines:
                state = json.loads(line)
                if token is None:
                    token = state.pop("token")
                    route = {k: state.get(k) for k in ("cafile", "capath", "proxy")}
                state.update(route)
                blocked = False
                if attempt and attempt.done:
                    attempt = None  # a new line lifts any previous refusal
                elif attempt and (state["age_s"] < SILENCE or state["active"] != attempt.args[0]["active"]):
                    attempt.cancel()
                    attempt = None
            continue  # drain queued snapshots (or EOF) before sending
        if due is None or time.monotonic() < due:
            continue
        if attempt and attempt.blocked:
            blocked = True
            attempt = None
            continue
        now = time.monotonic()
        next_send = now + INTERVAL
        import threading  # no networking or threads while the worker is healthy
        attempt = Attempt(state, token, now - state["at"], destination)
        threading.Thread(target=attempt.send, daemon=True).start()


if __name__ == "__main__":
    main()
