"""Host probes for offline tests of the user-level installer."""
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "server/static/connect.sh"
ORIGIN = "https://synthetic.invalid"


def render_installer(platform_name):
    # The fixture's home, work and Applications directories share a virtual root.
    # Keep checking for checkouts up to and including that root, even when the
    # host runs pytest with its temporary directory inside another checkout.
    source = SCRIPT.read_text().replace("__AR_SERVER_URL__", ORIGIN)
    probes = {
        'Path("/Applications")': 'home.parent / "Applications"',
        "platform = sys.platform": f"platform = {platform_name!r}",
        'os.path.lexists(p / ".git")': 'p not in home.parent.parents and os.path.lexists(p / ".git")',
    }
    for probe, replacement in probes.items():
        assert source.count(probe) == 1, probe
        source = source.replace(probe, replacement)
    return source
