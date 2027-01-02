"""No live feeds or third-party addresses in these fixtures."""
from io import BytesIO

import pytest

from server import import_proxy_ranges as importer, regions


def test_optional_site_import(tmp_path, monkeypatch):
    monkeypatch.setattr(regions, "HAS_BUNDLE", False)
    monkeypatch.setenv("AGENT_RUNTIME_DB", str(tmp_path / "runtime.db"))
    feeds = dict(zip(importer.FEEDS, (
        b"# geofeed\n203.0.113.128/25,US,,,\n2001:db8::/48,US,,,\n",
        b"203.0.113.0/25,GB,,,\n203.0.113.64/26,GB,,,\n",
    )))
    calls = []

    def get(url, timeout):
        calls.append(url)
        assert timeout > 0 and url.startswith("https://")
        return BytesIO(feeds[url])

    monkeypatch.setattr(importer, "urlopen", get)
    assert not regions.proxy_exit("203.0.113.9")
    assert calls == []
    target, count = importer.update(tmp_path)
    assert count == 2 and calls == list(importer.FEEDS)
    assert target.read_text().splitlines() == ["203.0.113.0/24", "2001:db8::/48"]
    for ip in ("203.0.113.9", "::ffff:203.0.113.255", "2001:db8::1"):
        assert regions.proxy_exit(ip)
    assert not regions.proxy_exit("203.0.112.255")
    assert not regions.proxy_exit("2001:db8:1::")
    for bad in (b"", b"<html>", b"0.0.0.0/0,US"):
        feeds[importer.FEEDS[1]] = bad
        with pytest.raises(ValueError):
            importer.update(tmp_path)
        assert target.read_text().splitlines() == ["203.0.113.0/24", "2001:db8::/48"]
    feeds[importer.FEEDS[1]] = b"198.51.100.0/24,DE,,,\n"
    importer.update(tmp_path)
    assert not regions.proxy_exit("203.0.113.9")
    assert regions.proxy_exit("198.51.100.1")
    target.unlink()
    assert not regions.proxy_exit("198.51.100.1")
