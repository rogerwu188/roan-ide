"""What the browser tests need from the machine they run on (not collected by pytest).

    from browser_env import needs_chrome, patient  # noqa: F401
    pytestmark = needs_chrome        # or @needs_chrome on the browser tests of a mixed file

needs_chrome: they start the installed desktop Google Chrome (playwright channel="chrome"), not a downloaded one.
patient: importing it gives every expect() of the file 30 s instead of 5. A check that passes returns at once, so
only a real failure waits; the 1.6 MB admin page can take over 5 s to load while other work is running."""
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect

CHROME = {"darwin": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"}.get(
    sys.platform, "/opt/google/chrome/chrome")   # where playwright looks for channel="chrome"

needs_chrome = pytest.mark.skipif(not Path(CHROME).exists(), reason=f"needs desktop Google Chrome ({CHROME})")


@pytest.fixture(autouse=True)
def patient():
    expect.set_options(timeout=30_000)
    yield
    expect.set_options(timeout=5_000)
