"""Private HTTP logging scope and durable installation identity."""
import contextvars
import logging
from contextlib import contextmanager

# HTTPX logs full upstream URLs at INFO. Suppress transport diagnostics only
# within this task's private send, without changing levels for unrelated traffic.
_PRIVATE_SEND = contextvars.ContextVar("private_model_send", default=False)


def _public_send(record):
    return not _PRIVATE_SEND.get()


for _logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy"):
    logging.getLogger(_logger).addFilter(_public_send)


@contextmanager
def private_transport(private=True):
    token = _PRIVATE_SEND.set(private)
    try:
        yield
    finally:
        _PRIVATE_SEND.reset(token)


def owner(site):
    # A reused subdomain or a new installation never inherits a previous customer's credentials.
    return f"{site.name}|{site.hostname}|{site.instance}"


