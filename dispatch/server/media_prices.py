"""Official list prices for generated images and videos, in USD.

Every figure is copied from the provider's public page. The pages carry no
publication date, so CHECKED is the UTC day on which they were read.
"""
import json
import re
from decimal import Decimal

CHECKED = "2026-12-27"
OPENAI = "https://developers.openai.com/docs/guides/image-generation"
MINIMAX = "https://platform.minimax.io/docs/guides/pricing-paygo"
# Output price per image: (1024x1024, 1536x1024 or 1024x1536).
_V26 = dict(low=("0.02472", "0.01992"), medium=("0.04347", "0.03396"), high=("0.05268", "0.04116"),
            xhigh=("0.09366", "0.07377"), max=("0.21072", "0.16464"))
IMAGES = {
    "gpt-image-2.6-sunburst": _V26, "gpt-image-2.6-flare": _V26,
    "gpt-image-2": dict(low=("0.00588", "0.00474"), medium=("0.05268", "0.04116"), high=("0.21072", "0.16464")),
}
DEFAULT_IMAGE = "gpt-image-2.6-sunburst"
DEFAULT_QUALITY = "high"   # what 2.6 uses when a request leaves the setting out
# Output price per second, by resolution. The first one is this table's default.
VIDEOS = {
    "minimax-h3": {"768P": "0.08", "2K": "0.13"},
    "minimax-h3-highspeed": {"768P": "0.06", "480P": "0.04"},
    "minimax-h3-lite": {"768P": "0.04", "480P": "0.025"},
    "minimax-h3-max": {"768P": "0.08", "1080P": "0.16", "480P": "0.05"},
    "minimax-h3-max-turbo": {"768P": "0.04", "1080P": "0.08", "480P": "0.025"},
    "minimax-h3-mg": {"768P": "0.04", "2K": "0.10"},
    "minimax-h3-nc": {"768P": "0.03", "480P": "0.022"},
}
# Price per video, by resolution and seconds.
CLIPS = {
    "minimax-hailuo-2.3-fast": {("768P", 6): "0.19", ("768P", 10): "0.32", ("1080P", 6): "0.33"},
    "minimax-hailuo-2.3": {("768P", 6): "0.28", ("768P", 10): "0.56", ("1080P", 6): "0.49"},
    "minimax-hailuo-02": {("768P", 6): "0.28", ("768P", 10): "0.56", ("1080P", 6): "0.49",
                          ("512P", 6): "0.10", ("512P", 10): "0.15"},
}
DEFAULT_VIDEO = "minimax-h3"
DEFAULT_SECONDS = 6
_SIZE = re.compile(r"(\d{2,5})\s*[xX*]\s*(\d{2,5})")
_EDGE = {"1K": 1024, "2K": 2048, "4K": 4096}


def _request(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _name(model, known):
    name = str(model or "").strip().lower().rsplit("/", 1)[-1]
    return next((k for k in sorted(known, key=len, reverse=True) if name == k or name.startswith(k + "-")), None)


def _positive(*values):
    for value in values:
        try:
            number = Decimal(str(value))
        except ArithmeticError:
            continue
        if number.is_finite() and number > 0:
            return number


def _image(model, request, count):
    name = _name(model, IMAGES)
    table = IMAGES[name or DEFAULT_IMAGE]
    quality = str(request.get("quality") or request.get("complexity") or "").lower()
    assumed = name is None or quality not in table
    if quality not in table:
        quality = DEFAULT_QUALITY
    text = str(request.get("size") or request.get("resolution") or "").strip().upper()
    size = _SIZE.search(text)
    if size:
        wide, high = int(size[1]), int(size[2])
    else:
        assumed |= text not in _EDGE
        wide = high = _EDGE.get(text, 1024)
        ratio = str(request.get("aspect_ratio") or "")
        if re.fullmatch(r"\d{1,2}:\d{1,2}", ratio) and len(set(ratio.split(":"))) == 2 and "0" not in ratio.split(":"):
            a, b = map(int, ratio.split(":"))
            high, wide = (wide * b // a, wide) if a > b else (high, high * a // b)
    square, oblong = map(Decimal, table[quality])
    price, base = (square, 1024 * 1024) if wide == high else (oblong, 1536 * 1024)
    if wide * high > base:
        # The page lists no larger sizes. Scale the nearest listed one by area.
        price = (price * wide * high / base).quantize(Decimal("1e-8"))
        assumed = True
    n = int(_positive(count, request.get("n"), 1))
    return dict(usd=price * n, unit=price, units=n, spec=f"{wide}x{high} {quality}", per="image", assumed=assumed,
                priced_as=name or DEFAULT_IMAGE, source=OPENAI, checked=CHECKED)


def _video(model, request, count, seconds):
    clip = _name(model, CLIPS)
    name = clip or _name(model, VIDEOS)
    text = str(request.get("resolution") or request.get("size") or "").strip().upper()
    if size := _SIZE.search(text):
        edge = min(int(size[1]), int(size[2]))
        text = "2K" if edge >= 1440 else "1080P" if edge >= 1080 else "768P" if edge >= 720 else "480P"
    length = _positive(seconds, request.get("duration"), request.get("seconds"))
    assumed = name is None or length is None
    length = length or Decimal(DEFAULT_SECONDS)
    n = int(_positive(count, 1))
    if clip:
        table = CLIPS[clip]
        spec = text if any(k[0] == text for k in table) else "768P"
        steps = sorted(k[1] for k in table if k[0] == spec)
        step = next((s for s in steps if s >= length), steps[-1])
        price, units, per = Decimal(table[spec, step]), n, "video"
        assumed |= spec != text or step != length
        label = f"{spec} {step}s"
    else:
        table = VIDEOS[name or DEFAULT_VIDEO]
        spec = text if text in table else next(iter(table))
        assumed |= spec != text
        # A recorded duration belongs to the whole job.
        units = length if seconds else length * n
        price, per, label = Decimal(table[spec]), "second", spec
    return dict(usd=price * units, unit=price, units=units, spec=label, per=per, assumed=assumed,
                priced_as=name or DEFAULT_VIDEO, source=MINIMAX, checked=CHECKED)


def quote(media_type, model, request=None, count=None, seconds=None):
    """Official price of one finished job. Unknown details use the default specification."""
    request = _request(request)
    if media_type == "video":
        return _video(model, request, count, seconds)
    return _image(model, request, count)
