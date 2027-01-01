"""Parts of the signed-out console: the languages, the header and the trial offer."""
import json
from dataclasses import dataclass
from html import escape

from starlette.datastructures import MutableHeaders

from server import i18n, login_links

LANGS = {"zh": "zh-CN", "en": "en", "ja": "ja", "es": "es", "ko": "ko"}


NAMES = {"zh": "中文", "en": "English", "ja": "日本語", "es": "Español", "ko": "한국어"}  # i18n-skip


class NoIndex:
    """Opt in only at the public handler, never by matching a path prefix or a user agent."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def response(message):
            if message["type"] == "http.response.start" and not scope.get("roan.public"):
                MutableHeaders(scope=message)["X-Robots-Tag"] = "noindex, nofollow"
            await send(message)

        await self.app(scope, receive, response)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


@dataclass(frozen=True)
class TrialApplication:
    amount: str


def _trial_label(lang, credit):
    if isinstance(credit, TrialApplication):
        return i18n.tr(lang, "申请试用，送 {0} 美元额度", credit.amount)
    if credit:
        return i18n.tr(lang, "免费试用，送 {0} 美元额度", credit)
    return i18n.tr(lang, "免费试用")


def _trial_link(source, label, *, hero=False, labels=""):
    cls = "lgTrial" if hero else "pgTry"
    return f'<a class="{cls}" href="/try?from={source}"{labels}>{escape(label)}</a>'


def login_actions(credit, *, lang=None, primary=True) -> tuple[str, str]:
    """The public home and full sign-in share one offer. /admin switches languages in place."""
    label = _trial_label(lang or "zh", credit)
    labels = ""
    if not lang:
        translations = {key: _trial_label(key, credit) for key in LANGS}
        labels = f' data-i18n-skip data-trial-labels="{escape(_json(translations))}"'
    hero = _trial_link("home-hero" if lang else "login-hero", label, hero=True, labels=labels)
    if not primary:
        return login_links.login_manual_html(), hero
    manual = login_links.login_manual_html("/admin#docs")
    header = i18n.page(manual, lang or "zh") + _trial_link("home", label, labels=labels)
    if lang:
        return header, hero
    return f'<nav id="loginNav" aria-label="页面导航">{header}</nav>', hero
