"""Optional systemd TCP listener, independent of the private attachment socket."""
import os
import socket


def descriptors():
    if os.getenv("LISTEN_PID") != str(os.getpid()):
        return None, None
    count = os.getenv("LISTEN_FDS")
    names = os.getenv("LISTEN_FDNAMES", "").split(":")
    if count == "1":
        return (3, None) if names == ["runtime-http"] else (None, 3)
    if count == "2" and sorted(names) == ["agent-runtime-relay.socket", "runtime-http"]:
        return 3 + names.index("runtime-http"), 3 + names.index("agent-runtime-relay.socket")
    return None, None


def listener(host, port):
    fd, _ = descriptors()
    if fd is None:
        if os.getenv("AGENT_RUNTIME_HTTP_ACTIVATION") == "1":
            raise RuntimeError("missing systemd HTTP listener")
        return None
    sock = socket.socket(fileno=fd)
    sock.set_inheritable(False)
    if (host not in ("127.0.0.1", "localhost") or sock.family != socket.AF_INET
            or sock.getsockname() != ("127.0.0.1", port)
            or sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
            or not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
        sock.close()
        raise RuntimeError("invalid systemd HTTP listener")
    return sock
