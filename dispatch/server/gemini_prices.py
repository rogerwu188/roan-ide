"""Google Gemini Developer API Standard text prices, per 1M tokens (paid tier).

Source: https://ai.google.dev/gemini-api/docs/pricing. That address redirects to
https://aistudio.google.com/docs/pricing, which serves the same document as Markdown
(or HTML whose <noscript><pre> holds the Markdown). Only the paid column of the
"Standard" table is used, and only for text tokens:
  Input price                      -> input (uncached prompt tokens)
  Output price (including thinking tokens) -> output; thinking tokens use this rate
  Context caching price            -> cache_read (per-token read; storage per hour is ignored)
Rows labelled "prompts <= Nk tokens" / "prompts > Nk" become short/long context tiers.
Time-limited rates ("through <date>" / "starting <date>") are resolved for the fetch day.
Batch/Flex/Priority tiers, free-tier prices and audio/image/video-only rates are never
borrowed. A covered model whose cells cannot be read unambiguously is skipped so the rest
of the document still publishes; a document with no readable covered model is rejected.
"""
import calendar
import html
import json
import logging
import re
from datetime import date
from decimal import Decimal
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

import httpx

SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"
ADAPTER = "gemini"
_REDIRECT_HOSTS = {"ai.google.dev", "aistudio.google.com"}
_NAME_RE = re.compile(r"gemini-[A-Za-z0-9][A-Za-z0-9._-]{0,72}")
# Text chat models a Gemini CLI run reports. Model IDs from the CLI may append a
# thinking-level suffix (e.g. gemini-4-neon-high); see base_model().
TEXT_MODELS = (
    "gemini-4-carbon", "gemini-4-neon", "gemini-helium", "gemini-4-hydrogen",
    "gemini-3.8-flash", "gemini-3.6-flash",
    "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
    "gemini-3.1-pro-preview", "gemini-3.1-pro-preview-customtools",
    "gemini-3-flash-preview", "gemini-2.5-flash-lite",
)
EFFORT_SUFFIXES = ("minimal", "low", "medium", "high", "xhigh")
_MODALITIES = {"text", "image", "video", "audio", "pdf", "document"}
_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_AMOUNT_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
_TIER_RE = re.compile(r"prompts\s*(<=|≤|>=|≥|<|>)\s*([0-9]+(?:\.[0-9]+)?)\s*([km])\b\s*(?:tokens?)?", re.I)
_THROUGH_RE = re.compile(r"through\s+([A-Za-z]+)\s+([0-9]{1,2}),\s*([0-9]{4})", re.I)
_START_RE = re.compile(r"starting\s+([A-Za-z]+)\s+([0-9]{1,2}),\s*([0-9]{4})", re.I)
_STORAGE_RE = re.compile(r"\bper hour\b|\bstorage price\b", re.I)
# Official parenthetical notes that carry no price qualifier. Anything else that is
# not an explicit modality list is rejected, never silently treated as text.
_IGNORED_NOTES = {"explicit caching is not supported"}
_MODALITY_WORDS = {"text": "text", "thinking": "thinking", "image": "image", "images": "image",
                   "video": "video", "audio": "audio", "pdf": "pdf", "document": "document"}
_MODALITY_SPLIT = re.compile(r"\s*(?:/|,)\s*|\s+and\s+", re.I)
_MODALITY_MODIFIER = re.compile(r"\s+(?:only|included)$", re.I)
_OTHER_UNIT_RE = re.compile(
    r"/\s*min\b|\bper min(?:ute)?\b|/\s*1,?000\b|\bper 1,?000\b|/\s*1k\b|\bper image\b|"
    r"\bper 10s\b|\bper second\b|\bper frame\b|\bequivalent to\b", re.I)
_HEADER = ["Feature", "Free Tier", "Paid Tier, per 1M tokens in USD"]
_LOG = logging.getLogger(__name__)


class _Item(NamedTuple):
    amount: str
    modalities: tuple
    tier: str
    limit: int
    start: date
    until: date


def is_gemini_name(model):
    return isinstance(model, str) and bool(_NAME_RE.fullmatch(model))


def base_model(model):
    """The priced model ID for a CLI-reported model, or None when it is not covered.

    Only a single explicit thinking-level suffix is stripped, and only when the
    remaining ID is a covered model. Nothing else is normalised or guessed.
    """
    if not isinstance(model, str):
        return None
    if model in TEXT_MODELS:
        return model
    for suffix in EFFORT_SUFFIXES:
        tail = "-" + suffix
        if model.endswith(tail) and model[:-len(tail)] in TEXT_MODELS:
            return model[:-len(tail)]
    return None


def publication_model(model):
    """A text model slug eligible for lookup, not proof that a price exists."""
    if not is_gemini_name(model):
        return None
    stem, _, effort = model.rpartition("-")
    if effort in EFFORT_SUFFIXES:
        model = stem
    parts = model.split("-")
    if (not re.fullmatch(r"gemini-[a-z0-9]+(?:[.-][a-z0-9]+)*", model)
            or parts[-1] in EFFORT_SUFFIXES
            or set(parts) & {"audio", "image", "video", "live", "tts", "embedding", "robotics",
                             "batch", "priority", "flex"}):
        return None
    return model


def _cell_text(raw):
    # Only real tags: "prompts <= 200k ... prompts > 200k" must survive the "<" and ">".
    text = re.sub(r"</?[A-Za-z][^>]*>", "", raw)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _classify(qualifier, amount):
    q = qualifier.strip()
    if _STORAGE_RE.search(q):
        return None  # cache storage per hour is not a per-token usage rate
    if _OTHER_UNIT_RE.search(q):
        raise ValueError("non-token price unit")
    if re.search(r"\bor\b", q, re.I):
        raise ValueError("alternative price")
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,12})?", amount) or Decimal(amount) <= 0:
        raise ValueError("invalid rate")
    modalities = []

    def paren(match):
        content = re.sub(r"\s+", " ", match.group(1)).strip()
        if content.lower().rstrip(".") in _IGNORED_NOTES:
            return " "
        parts = [p for p in _MODALITY_SPLIT.split(content) if p.strip()]
        words = []
        for part in parts:
            word = _MODALITY_MODIFIER.sub("", part.strip()).strip().lower()
            if word not in _MODALITY_WORDS:
                raise ValueError("unexpected note")
            words.append(_MODALITY_WORDS[word])
        if not words:
            raise ValueError("unexpected note")
        if modalities:
            raise ValueError("duplicate modality")
        for word in words:
            if word not in modalities:
                modalities.append(word)
        return " "

    q = re.sub(r"\(([^()]*)\)", paren, q)
    q = re.sub(r"\bimplicit caching only\b", " ", q, flags=re.I)
    tier = limit = None
    match = _TIER_RE.search(q)
    if match:
        op, number, unit = match.groups()
        value = Decimal(number) * (1000 if unit.lower() == "k" else 1_000_000)
        if value != value.to_integral_value() or value <= 0:
            raise ValueError("bad context limit")
        if op in ("<=", "≤"):
            tier = "short"
        elif op == ">":
            tier = "long"
        else:
            raise ValueError("unknown context rule")
        limit = int(value)
        q = q[:match.start()] + " " + q[match.end():]
    if re.search(r"\bprompts?\b", q, re.I):
        raise ValueError("unparsed context rule")
    start = until = None
    for pattern, kind in ((_THROUGH_RE, "until"), (_START_RE, "start")):
        for match in list(pattern.finditer(q)):
            month = _MONTHS.get(match.group(1).lower())
            if month is None:
                raise ValueError("bad month")
            try:
                value = date(int(match.group(3)), month, int(match.group(2)))
            except ValueError as exc:
                raise ValueError("bad date") from exc
            if kind == "until":
                if until is not None:
                    raise ValueError("duplicate date")
                until = value
            else:
                if start is not None:
                    raise ValueError("duplicate date")
                start = value
            q = q[:match.start()] + " " + q[match.end():]
    if re.search(r"\b(?:through|starting|until|before|after|from)\b", q, re.I):
        raise ValueError("unparsed effective date")
    if re.sub(r"[^A-Za-z]+", "", q):
        raise ValueError("unexpected qualifier")
    return _Item(amount, tuple(modalities), tier, limit, start, until)


def _parse_cell(text):
    text = re.sub(r"\s+", " ", (text or "").replace("\\", " ")).strip()
    if not text:
        raise ValueError("empty price cell")
    matches = list(_AMOUNT_RE.finditer(text))
    if not matches or text[:matches[0].start()].strip():
        raise ValueError("no price")
    items = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        item = _classify(text[match.end():end], match.group(1))
        if item is not None:
            items.append(item)
    if not items:
        raise ValueError("no token price")
    return items


def _windows(items):
    """Non-overlapping effective windows for one price row (dated offers kept as a schedule)."""
    if not items:
        raise ValueError("no text price")
    ordered = sorted(items, key=lambda it: (it.start or date.min, it.until or date.max))
    out = []
    for it in ordered:
        if it.start is not None and it.until is not None and it.until < it.start:
            raise ValueError("invalid date window")
        if out:
            previous = out[-1]
            # A later offer needs an explicit start after the earlier one's known end.
            if previous[1] is None or it.start is None or previous[1] >= it.start:
                raise ValueError("ambiguous flat rate" if it.tier is None else "ambiguous context rate")
        out.append((it.start, it.until, it.amount, it.limit))
    return out


def _row_periods(items):
    candidates = [it for it in items if not it.modalities or "text" in it.modalities]
    if not candidates:
        raise ValueError("no text price")
    flat = [it for it in candidates if it.tier is None]
    tiered = [it for it in candidates if it.tier is not None]
    if flat and tiered:
        raise ValueError("mixed tier and flat rates")
    if flat:
        return [dict(start=s, until=u, short_limit=None, value=amount, long=None)
                for s, u, amount, _ in _windows(flat)]
    shorts = [it for it in tiered if it.tier == "short"]
    longs = [it for it in tiered if it.tier == "long"]
    if not shorts or not longs:
        raise ValueError("incomplete context tiers")
    short_windows, long_windows = _windows(shorts), _windows(longs)
    if len(short_windows) != len(long_windows):
        raise ValueError("incomplete context tiers")
    periods = []
    for (s, u, amount, limit), (s2, u2, long_amount, limit2) in zip(short_windows, long_windows):
        if (s, u) != (s2, u2) or limit != limit2 or limit is None:
            raise ValueError("incomplete context tiers")
        periods.append(dict(start=s, until=u, short_limit=limit, value=amount, long=long_amount))
    return periods


def _text_input(label):
    if label == "Input price":
        return True
    # A text modality inside a purpose-limited row is not a general text price.
    match = re.fullmatch(r"Input price \(([^()]*)\)", label)
    if not match:
        return False
    parts = {_MODALITY_MODIFIER.sub("", part.strip()).lower() for part in _MODALITY_SPLIT.split(match[1])}
    return "text" in parts and all(_MODALITY_WORDS.get(part) in _MODALITIES for part in parts)


def _standard_table(lines):
    for index, line in enumerate(lines):
        if line.strip() == "Standard":
            break
    else:
        raise ValueError("no standard tier")
    start = index + 1
    while start < len(lines) and not lines[start].strip():
        start += 1
    if start >= len(lines) or not lines[start].strip().startswith("<table"):
        raise ValueError("standard table missing")
    end = start
    while end < len(lines) and not lines[end].strip().startswith("</table>"):
        end += 1
    if end >= len(lines):
        raise ValueError("unterminated table")
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", "\n".join(lines[start:end + 1]), re.S):
        rows.append([_cell_text(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)])
    if not rows or rows[0] != _HEADER:
        raise ValueError("unexpected standard columns")
    out = []
    for cells in rows[1:]:
        if len(cells) != 3:
            raise ValueError("unexpected row")
        out.append((cells[0], cells[2]))
    return out


def _rates(section, day):
    rows = _standard_table(section)

    def find(predicate, what):
        found = [(label, cell) for label, cell in rows if predicate(label)]
        if len(found) != 1:
            raise ValueError(f"expected one {what}")
        return found[0]

    _, input_cell = find(_text_input, "input row")
    _, output_cell = find(lambda label: label == "Output price (including thinking tokens)", "output row")
    _, cache_cell = find(lambda label: label == "Context caching price", "cache row")
    inp = _row_periods(_parse_cell(input_cell))
    out = _row_periods(_parse_cell(output_cell))
    cache = _row_periods(_parse_cell(cache_cell))
    tiers = {p["short_limit"] is None for row in (inp, out, cache) for p in row}
    if len(tiers) != 1:
        raise ValueError("inconsistent tier layout")
    limits = lambda row: [p["short_limit"] for p in row]
    if limits(inp) != limits(out) or limits(inp) != limits(cache):
        raise ValueError("inconsistent context limit")
    windows = lambda row: [(p["start"], p["until"]) for p in row]
    if windows(inp) != windows(out) or windows(inp) != windows(cache):
        raise ValueError("inconsistent date windows")
    periods = []
    for p, q, r in zip(inp, out, cache):
        periods.append(dict(
            start=p["start"], until=p["until"], short_limit=p["short_limit"],
            input=p["value"], output=q["value"], cache_read=r["value"],
            long_input=p["long"], long_output=q["long"], long_cache_read=r["long"]))
    active = [p for p in periods
              if (p["start"] is None or day >= p["start"]) and (p["until"] is None or day <= p["until"])]
    if not active:
        raise ValueError("no effective text rate")
    if len(active) != 1:
        raise ValueError("ambiguous flat rate")
    p = active[0]
    return dict(short_limit=p["short_limit"], input=p["input"], output=p["output"], cache_read=p["cache_read"],
                long_input=p["long_input"], long_output=p["long_output"],
                long_cache_read=p["long_cache_read"]), periods


def _sections(lines):
    starts = [i for i, line in enumerate(lines) if line.startswith("## ")]
    starts.append(len(lines))
    return [lines[a:b] for a, b in zip(starts, starts[1:])]


def _slugs(section):
    paragraph, started = [], False
    for line in section[1:]:
        text = line.strip()
        if not text:
            if started:
                break
            continue
        if text.startswith("*[") or started:
            started = True
            paragraph.append(text)
            if text.endswith("*"):
                break
        else:
            break
    return re.findall(r"`(gemini-[^`]+)`", "\n".join(paragraph))


def _period_json(period):
    return {"from": period["start"].isoformat() if period["start"] else None,
            "until": period["until"].isoformat() if period["until"] else None,
            "short_limit": period["short_limit"],
            "input": period["input"], "output": period["output"], "cache_read": period["cache_read"],
            "long_input": period["long_input"], "long_output": period["long_output"],
            "long_cache_read": period["long_cache_read"]}


def _parse_document(document, day):
    try:
        target = date.fromisoformat(day)
    except (TypeError, ValueError) as exc:
        raise ValueError("bad day") from exc
    if target.isoformat() != day or not isinstance(document, str):
        raise ValueError("bad day or document")
    models = {}
    for section in _sections(document.splitlines()):
        slugs = [slug for slug in _slugs(section) if publication_model(slug) == slug]
        if not slugs:
            continue
        try:
            values, periods = _rates(section, target)
        except ValueError as exc:
            _LOG.warning("Gemini price skipped for %s (%s)", ",".join(slugs), exc)
            continue
        for slug in slugs:
            if slug in models:
                raise ValueError("duplicate model section")
            models[slug] = (values, [_period_json(period) for period in periods])
    if not models:
        raise ValueError("no supported gemini rates")
    return models


def parse(document, day):
    """Return {model: rates} for covered text models effective on day (ISO date)."""
    return {model: values for model, (values, _) in _parse_document(document, day).items()}


def records(document, day, *, source=SOURCE, adapter=ADAPTER):
    """Rows for official_gemini_prices, one per priced model, with all dated price periods."""
    out = []
    for model, (row, periods) in sorted(_parse_document(document, day).items()):
        out.append((adapter, model, day, source, row["short_limit"], row["input"], row["output"],
                    row["cache_read"], row["long_input"], row["long_output"], row["long_cache_read"],
                    json.dumps(periods, separators=(",", ":"))))
    return out


def _iso_or_none(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("bad date")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("bad date")
    return parsed


def period_for(periods, day):
    """The stored rate period valid on day, or None when expired, in a gap or malformed."""
    try:
        target = date.fromisoformat(day)
        if target.isoformat() != day:
            return None
        data = json.loads(periods) if isinstance(periods, str) else periods
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(data, list) or not data:
        return None
    active = []
    for item in data:
        if not isinstance(item, dict):
            return None
        try:
            start, until = _iso_or_none(item.get("from")), _iso_or_none(item.get("until"))
        except ValueError:
            return None
        if start is not None and until is not None and until < start:
            return None
        if (start is None or target >= start) and (until is None or target <= until):
            active.append(item)
    if len(active) != 1:
        return None
    chosen = active[0]
    limit = chosen.get("short_limit")
    if limit is not None and (type(limit) is not int or limit <= 0):
        return None
    for key in ("input", "output", "cache_read"):
        if not isinstance(chosen.get(key), str):
            return None
    for key in ("long_input", "long_output", "long_cache_read"):
        if chosen.get(key) is not None and not isinstance(chosen.get(key), str):
            return None
    return chosen


def _redirect(current, location):
    if not isinstance(location, str) or not location.strip():
        raise ValueError("missing redirect")
    target = urljoin(current, location.strip())
    parts = urlsplit(target)
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or parts.username is not None or parts.password is not None
            or parts.port is not None or host not in _REDIRECT_HOSTS):
        raise ValueError("unexpected redirect")
    return target


def _document(text, content_type=""):
    if "text/html" in content_type or text.lstrip().lower().startswith("<!doctype html"):
        match = re.search(r"<noscript>\s*<pre>(.*?)</pre>\s*</noscript>", text, re.S)
        if not match:
            raise ValueError("unknown document")
        text = html.unescape(match.group(1))
    if "<table" not in text and "## " not in text:
        raise ValueError("unknown document")
    return text


def fetch(url=SOURCE, *, timeout=6.0, max_bytes=2_000_000):
    """Fetch the official document; follow only official https redirects."""
    current = url
    for _ in range(4):
        with httpx.stream("GET", current, timeout=timeout, follow_redirects=False, trust_env=False,
                          headers={"Accept": "text/markdown, text/plain;q=0.9, text/html;q=0.8"}) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                current = _redirect(current, response.headers.get("location"))
                continue
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("incomplete document")
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise ValueError("oversized document")
            return _document(data.decode("utf-8"), content_type)
    raise ValueError("too many redirects")
