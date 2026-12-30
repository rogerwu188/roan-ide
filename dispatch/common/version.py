"""The one version constant. Every outbound HTTP request (worker, ar.py, install-worker.sh enrollment)
sends USER_AGENT, so the tunnel/WAF sees a named client instead of a library default."""
VERSION = "0.4.1"
USER_AGENT = f"agent-runtime/{VERSION}"
