"""The admin page is prepared after the other start work, so the first requests do not wait for it."""
import inspect

from server import app


def test_page_is_prepared_after_the_first_requests():
    assert app.WARM_ADMIN_DELAY >= 10
    text = inspect.getsource(app.after_listen)
    wait, work = text.index("asyncio.sleep(WARM_ADMIN_DELAY)"), text.index("asyncio.to_thread(fn)")
    assert "if fn is warm_admin:" in text[:wait] and wait < work
    order = text[text.index("for fn in ("):].split(")", 1)[0]
    assert order.rstrip().endswith("warm_admin")
