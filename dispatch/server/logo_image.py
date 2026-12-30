"""Decode an uploaded PNG or WebP logo in memory, with the standard library only (the scheduler has no image package).

PNG and lossless WebP are decoded to the last pixel. A lossy WebP (VP8) bit stream has no invalid symbols, so what a
decoder can reject there is checked: the key frame header, the size, and that every partition is present."""
import re
import zlib

MAX_SIDE = 1024


class BadImage(ValueError):
    pass


def need(ok):
    if not ok:
        raise BadImage()


def check(raw: bytes) -> str:
    """The MIME type of a complete, still PNG or WebP picture no larger than MAX_SIDE. Raises BadImage."""
    try:
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            _png(raw)
            return "image/png"
        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            _webp(raw)
            return "image/webp"
    except (IndexError, zlib.error):
        pass
    raise BadImage()


def _side(width, height):
    need(0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE)


# ---- PNG
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def _png(raw):
    pos, data, head, palette, done = 8, [], None, 0, False
    previous = None
    while pos < len(raw):
        need(not done and pos + 12 <= len(raw))
        size, kind = int.from_bytes(raw[pos:pos + 4], "big"), raw[pos + 4:pos + 8]
        end = pos + 12 + size
        need(end <= len(raw) and re.fullmatch(rb"[A-Za-z]{4}", kind))
        body = raw[pos + 8:end - 4]
        need(zlib.crc32(kind + body) == int.from_bytes(raw[end - 4:end], "big"))
        need((head is None) == (kind == b"IHDR"))
        if kind == b"IHDR":
            need(size == 13)
            width, height = int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big")
            depth, color, compression, filtering, interlace = body[8:]
            _side(width, height)
            need(depth in _DEPTHS.get(color, ()) and not compression and not filtering and interlace < 2)
            head = True
        elif kind == b"PLTE":
            need(not data and not palette and size and size % 3 == 0 and size <= 768)
            palette = size // 3
        elif kind == b"IDAT":
            need(not data or previous == b"IDAT")
            data.append(body)
        elif kind == b"IEND":
            need(not size)
            done = True
        else:
            need(kind[0] & 32 and kind != b"acTL")   # only optional chunks may be unknown; no animation
        previous, pos = kind, end
    need(done and data and (color != 3 or palette))
    bits = _CHANNELS[color] * depth
    passes = [(width, height)] if not interlace else [
        ((width - x + dx - 1) // dx, (height - y + dy - 1) // dy) for x, y, dx, dy in _ADAM7]
    rows = [(1 + (w * bits + 7) // 8, h) for w, h in passes if w > 0 and h > 0]
    total = sum(row * h for row, h in rows)
    stream = zlib.decompressobj()
    pixels = stream.decompress(b"".join(data), total + 1)
    need(len(pixels) == total and stream.eof)
    at = 0
    for row, h in rows:
        need(max(pixels[at:at + row * h:row]) <= 4)
        at += row * h


# ---- WebP
def _webp(raw):
    need(int.from_bytes(raw[4:8], "little") + 8 == len(raw))
    pos, chunks = 12, []
    while pos < len(raw):
        size = int.from_bytes(raw[pos + 4:pos + 8], "little")
        end = pos + 8 + size
        need(pos + 8 <= len(raw) and end + size % 2 <= len(raw))
        chunks.append((raw[pos:pos + 4], raw[pos + 8:end]))
        pos = end + size % 2
    kinds = [k for k, _ in chunks]
    need(kinds and b"ANIM" not in kinds and b"ANMF" not in kinds and kinds.count(b"VP8 ") + kinds.count(b"VP8L") == 1)
    canvas = None
    if kinds[0] == b"VP8X":
        head = chunks[0][1]
        need(len(head) == 10)
        canvas = int.from_bytes(head[4:7], "little") + 1, int.from_bytes(head[7:10], "little") + 1
        _side(*canvas)
    else:
        need(kinds[0] in (b"VP8 ", b"VP8L"))
    parts = dict(chunks)
    if b"VP8L" in parts:
        body = parts[b"VP8L"]
        need(len(body) > 5 and body[0] == 0x2F)
        head = int.from_bytes(body[1:5], "little")
        size = (head & 0x3FFF) + 1, (head >> 14 & 0x3FFF) + 1
        need(head >> 29 == 0)
        _side(*size)
        _Lossless(body[5:]).picture(*size)
    else:
        size = _lossy(parts[b"VP8 "])
        if b"ALPH" in parts:
            _alpha(parts[b"ALPH"], *size)
    need(canvas in (None, size))


def _alpha(body, width, height):
    need(len(body) > 1 and body[0] & 3 < 2)
    if body[0] & 3:
        _Lossless(body[1:]).picture(width, height)
    else:
        need(len(body) - 1 >= width * height)


def _lossy(body):
    tag = int.from_bytes(body[:3], "little")
    first = tag >> 5
    need(len(body) > 10 and not tag & 1 and (tag >> 1 & 7) <= 3 and tag >> 4 & 1 and body[3:6] == b"\x9d\x01\x2a")
    size = int.from_bytes(body[6:8], "little") & 0x3FFF, int.from_bytes(body[8:10], "little") & 0x3FFF
    _side(*size)
    need(first and 10 + first <= len(body))
    header = _Boolean(body[10:10 + first])
    bits, flag = header.bits, lambda: header.bits(1)
    bits(2)
    if flag():   # segments
        tree, values = flag(), flag()
        if values:
            flag()
            for width in (7,) * 4 + (6,) * 4:
                if flag():
                    bits(width + 1)
        if tree:
            for _ in range(3):
                if flag():
                    bits(8)
    bits(10)   # loop filter
    if flag() and flag():
        for _ in range(8):
            if flag():
                bits(7)
    count = 1 << bits(2)
    at = 10 + first + 3 * (count - 1)
    for i in range(count - 1):
        n = 10 + first + 3 * i
        at += int.from_bytes(body[n:n + 3], "little")
    need(at < len(body))
    return size


class _Boolean:
    """The VP8 arithmetic decoder, for the even-probability header fields."""

    def __init__(self, data):
        self.data, self.pos, self.value, self.range, self.count = data, 2, int.from_bytes(data[:2], "big"), 255, 0

    def bits(self, n):
        out = 0
        for _ in range(n):
            split = 1 + ((self.range - 1) * 128 >> 8)
            bit = self.value >= split << 8
            if bit:
                self.range -= split
                self.value -= split << 8
            else:
                self.range = split
            while self.range < 128:
                self.value <<= 1
                self.range <<= 1
                self.count += 1
                if self.count == 8:
                    self.count = 0
                    need(self.pos < len(self.data))
                    self.value |= self.data[self.pos]
                    self.pos += 1
            out = out << 1 | bit
        return out


_LENGTH_ORDER = (17, 18, 0, 1, 2, 3, 4, 5, 16, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15)
# distance codes 1..120: (rows up << 4) | (8 - columns)
_NEAR = bytes.fromhex(
    "18071719280627291 61a262a38053739151b363a252b480447491 41c353b464a242c58454b343c03"
    "5759131d565a232d444c555b333d6802676912 1e666a222e545c434d656b323e78017779535d111f"
    "646c424e767a212f757b313f636d525e00747c414f1020626e30737d515f40727e616f50717f6070".replace(" ", ""))
_MAX_GROUPS = 4096   # far above what encoders write for a picture of this size


class _Lossless:
    """A VP8L image stream (RFC 9649)."""

    def __init__(self, data):
        self.data, self.pos, self.value, self.count = data, 0, 0, 0

    def bits(self, n):
        while self.count < n:
            need(self.pos < len(self.data))
            self.value |= self.data[self.pos] << self.count
            self.pos += 1
            self.count += 8
        out = self.value & (1 << n) - 1
        self.value >>= n
        self.count -= n
        return out

    def picture(self, width, height):
        seen = set()
        while self.bits(1):
            kind = self.bits(2)
            need(kind not in seen)
            seen.add(kind)
            if kind < 2:       # predictor, color
                shift = self.bits(3) + 2
                self.image(_blocks(width, shift), _blocks(height, shift))
            elif kind == 3:    # palette
                colors = self.bits(8) + 1
                self.image(colors, 1)
                width = _blocks(width, 0 if colors > 16 else 1 if colors > 4 else 2 if colors > 2 else 3)
        self.image(width, height, True)

    def image(self, width, height, main=False):
        """The pixels of a helper image. The main image is decoded the same way, but its pixels are not kept."""
        cache_bits = self.bits(4) if self.bits(1) else 0
        cache = [0] * (1 << cache_bits) if cache_bits else []
        need(cache_bits <= 11)
        groups, shift, chosen, blocks = 1, 0, None, 0
        if main and self.bits(1):
            shift = self.bits(3) + 2
            blocks = _blocks(width, shift)
            chosen = [p >> 8 & 0xFFFF for p in self.image(blocks, _blocks(height, shift))]
            groups = max(chosen) + 1
            need(groups <= _MAX_GROUPS)
        alphabets = 280 + len(cache), 256, 256, 256, 40
        codes = [[self.code(n) for n in alphabets] for _ in range(groups)]
        total, at, out = width * height, 0, [] if not main else None
        symbol, group = self.symbol, codes[0]
        while at < total:
            if chosen:
                group = codes[chosen[(at // width >> shift) * blocks + (at % width >> shift)]]
            green = symbol(group[0])
            if green < 256:
                red, blue, alpha = symbol(group[1]), symbol(group[2]), symbol(group[3])
                at += 1
                if out is not None:
                    pixel = alpha << 24 | red << 16 | green << 8 | blue
                    out.append(pixel)
                    if cache:
                        cache[(pixel * 0x1E35A7BD & 0xFFFFFFFF) >> 32 - cache_bits] = pixel
            elif green < 280:
                length, distance = self.number(green - 256), self.number(symbol(group[4]))
                if distance > 120:
                    distance -= 120
                else:
                    near = _NEAR[distance - 1]
                    distance = max(1, (near >> 4) * width + 8 - (near & 15))
                need(distance <= at and at + length <= total)
                at += length
                if out is not None:
                    for _ in range(length):
                        pixel = out[-distance]
                        out.append(pixel)
                        if cache:
                            cache[(pixel * 0x1E35A7BD & 0xFFFFFFFF) >> 32 - cache_bits] = pixel
            else:
                at += 1
                if out is not None:
                    out.append(cache[green - 280])
        return out

    def number(self, prefix):
        if prefix < 4:
            return prefix + 1
        extra = prefix - 2 >> 1
        return (2 + (prefix & 1) << extra) + self.bits(extra) + 1

    def code(self, alphabet):
        lengths = [0] * alphabet
        if self.bits(1):
            two = self.bits(1)
            symbols = [self.bits(8 if self.bits(1) else 1)]
            if two:
                symbols.append(self.bits(8))
            need(max(symbols) < alphabet)
            for s in symbols:
                lengths[s] = 1
            return _table(lengths)
        head = [0] * 19
        for i in range(self.bits(4) + 4):
            head[_LENGTH_ORDER[i]] = self.bits(3)
        table = _table(head)
        left = 2 + self.bits(2 + 2 * self.bits(3)) if self.bits(1) else alphabet
        need(left <= alphabet)
        at, previous = 0, 8
        while at < alphabet and left:
            left -= 1
            n = self.symbol(table)
            if n < 16:
                lengths[at] = n
                at += 1
                previous = n or previous
                continue
            repeat = 3 + self.bits(2) if n == 16 else 3 + self.bits(3) if n == 17 else 11 + self.bits(7)
            need(at + repeat <= alphabet)
            if n == 16:
                lengths[at:at + repeat] = [previous] * repeat
            at += repeat
        return _table(lengths)

    def symbol(self, table):
        """table: (the only symbol, None, None) or (None, first 8 bits -> (length, symbol), longer codes)."""
        only, short, long = table
        if short is None:
            return only
        while self.count < 15 and self.pos < len(self.data):
            self.value |= self.data[self.pos] << self.count
            self.pos += 1
            self.count += 8
        hit = short[self.value & 255]
        if hit is None:
            for n in range(9, 16):
                s = long.get((n, self.value & (1 << n) - 1))
                if s is not None:
                    hit = n, s
                    break
        need(hit and hit[0] <= self.count)
        self.value >>= hit[0]
        self.count -= hit[0]
        return hit[1]


def _blocks(n, shift):
    return n + (1 << shift) - 1 >> shift


def _table(lengths):
    used = sorted((n, s) for s, n in enumerate(lengths) if n)
    need(used)
    if len(used) == 1:
        return used[0][1], None, None
    need(sum(1 << 15 - n for n, _ in used) == 1 << 15)   # neither missing nor ambiguous codes
    short, long, code, previous = [None] * 256, {}, 0, 0
    for n, s in used:
        code <<= n - previous
        previous = n
        flipped = int(format(code, f"0{n}b")[::-1], 2)
        if n > 8:
            long[n, flipped] = s
        else:
            for i in range(flipped, 256, 1 << n):
                short[i] = n, s
        code += 1
    return None, short, long
