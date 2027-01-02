"""Import optional exit ranges for this site. Run directly with Python 3.10+."""
import argparse
import csv
import ipaddress
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

FEEDS = (
    "https://api.cloudflare.com/local-ip-ranges.csv",
    "https://mask-api.icloud.com/egress-ip-ranges.csv",
)
MAX_BYTES = 32 * 1024 * 1024


def fetch(url):
    with urlopen(url, timeout=30) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"Feed too large: {url}")
    networks = []
    for row in csv.reader(data.decode("utf-8-sig").splitlines(), strict=True):
        if not row:
            continue
        prefix = row[0].strip()
        if not prefix or prefix.startswith("#") or prefix.lower() in ("ip_prefix", "network", "prefix", "cidr"):
            continue
        if "/" not in prefix:
            raise ValueError(f"Expected a CIDR in {url}")
        net = ipaddress.ip_network(prefix)
        if not net.prefixlen:
            raise ValueError(f"Unexpected default route in {url}")
        networks.append(net)
    if not networks:
        raise ValueError(f"Empty feed: {url}")
    return networks


def update(directory):
    # Validate both feeds before replacing the last successful import. The offline
    # lookup uses binary search and needs disjoint, sorted ranges per family.
    networks = [net for url in FEEDS for net in fetch(url)]
    merged = [net for version in (4, 6) for net in ipaddress.collapse_addresses(
        n for n in networks if n.version == version)]
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "proxy_ranges.txt"
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as out:
        temp = Path(out.name)
        try:
            out.writelines(f"{net}\n" for net in merged)
            out.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return target, len(merged)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=Path.home() / ".roan-os/data",
                        help="Directory containing this site's runtime.db (defaults to local mode)")
    try:
        path, count = update(parser.parse_args().directory)
    except (OSError, ValueError, csv.Error) as error:
        raise SystemExit(f"Import failed: {error}") from None
    print(f"Imported {count} ranges into {path}")
