"""Child processes of the worker's own commands (git, pip, uv, tar). Ended with their whole group, and never waited for
without a limit: a process inside a system call on a dead disk outlives SIGKILL, and a grandchild in a session of its
own (ssh's shared connection) keeps the pipes open after everything else has gone."""
import os
import signal
import subprocess
from contextlib import contextmanager

END_S = 5


def _gone(p):
    try:
        p.wait(timeout=END_S)
    except subprocess.TimeoutExpired:
        pass                        # Python reaps it when it does go (subprocess._cleanup)


def close(p):
    for pipe in (p.stdin, p.stdout, p.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:         # what stdin still held
                pass


def end(p):
    """The whole group of a child(), and its pipes."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):   # gone already (macOS says EPERM for a zombie's group)
        pass
    _gone(p)
    close(p)


@contextmanager
def child(cmd, **kwargs):
    """subprocess.Popen as a context, in a process group of its own. Leaving it waits END_S at most."""
    p = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    try:
        yield p
    finally:
        close(p)
        _gone(p)


def run(cmd, timeout, **kwargs) -> tuple:
    """(exit code, output, errors) as bytes; subprocess.TimeoutExpired once the whole group was ended."""
    with child(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as p:
        try:
            out, err = p.communicate(timeout=timeout)
        except BaseException:
            end(p)
            raise
    return p.returncode, out, err


def release(proc):
    """The pipes of an asyncio child that is over. asyncio itself keeps them until every holder has closed them."""
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        transport.close()
