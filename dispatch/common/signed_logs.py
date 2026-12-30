"""Keep signed object-store requests out of HTTP client diagnostics."""
import logging


def _safe_request(record):
    # httpx logs the full request URL at INFO even when no application code logs it.
    return "x-amz-signature=" not in record.getMessage().lower()


for name in ("httpx", "httpcore.http11", "httpcore.http2", "httpcore.connection"):
    logging.getLogger(name).addFilter(_safe_request)
