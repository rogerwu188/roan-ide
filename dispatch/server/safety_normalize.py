"""Bounded text views for local inspection. No writes to caller messages or decoding of media."""
import base64
import binascii
import re
from urllib.parse import unquote_to_bytes

MAX_BYTES = 4096
MAX_SEGMENTS = 8
# Only characters used in the rule vocabulary. Avoid changing unrelated scripts.
_TRAD = (  # i18n-skip
    "製制 彈弹 槍枪 藥药 體体 國国 網网 絡络 寫写 編编 駭黑 馬马 軟软 鍵键 錄录 竊窃 盜盗 號号 帳账 戶户 碼码 釣钓 "
    "魚鱼 郵邮 騙骗 詐诈 證证 偽伪 護护 銀银 錢钱 賣卖 買买 頁页 繞绕 過过 驗验 輸输 請请 給给 個个 幫帮 開开 發发 "
    "設设 計计 實实 現现 機机 關关 閉闭 殺杀 無无 隱隐 顯显 內内 鏈链 維维 訓训 練练 數数 據据 對对 話话 樣样 調调 "
    "餾馏 復复 複复 補补 傷伤 殘残 勵励 飲饮 亂乱 厭厌 兒儿 歲岁 學学 產产 圖图 換换 臉脸 視视 頻频 脫脱 穢秽 風风 "
    "極极 義义 組组 織织 傳传 資资 劃划 襲袭 擊击 誘诱 針针 種种 動动 賀贺 輻辐 車车 輛辆 運运 軍军 販贩 規规 電电 "
    "醫医 備备 癱瘫 瘓痪 壞坏 進进 權权 礎础 選选 舉举 聞闻 佈布 壓压 誌志 競竞 訊讯 註注 冊册 養养 評评 論论 擾扰 "
    "監监 蹤踪 庫库 會会 隊队 賭赌 場场 賽赛 試试 說说 遊游 戲戏 虛虚 構构 範范 預预 報报 導导 識识 別别 檢检 測测 "
    "討讨 譯译 緊紧 療疗 應应 該该 麼么 簡简 單单 尋寻 讓让 轉转 類类 畫画 獲获 貼贴 詳详 細细 來来 覽览 髮发 雙双 "
    "變变 黨党 劑剂 還还 務务 參参 懷怀 費费 點点 達达 詞词 語语 順顺 檔档 覺觉 當当 遠远 盡尽 稱称 違违 獄狱 級级 "
    "攜携 離离 邊边 門门 連连 強强 與与 "
)
_FOLD = {ord(a): b for a, b in _TRAD.split()}
_FOLD.update({i: chr(i - 0xFEE0) for i in range(0xFF01, 0xFF5F)})
_FOLD[0x3000] = " "
for _start, _end in ((0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0xE0000, 0xE007F),
                     (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0x061C, 0x061C), (0xAD, 0xAD)):
    _FOLD.update(dict.fromkeys(range(_start, _end + 1)))
_NEEDS_FOLD = re.compile("[\u0370-\u052f" + "".join(chr(i) for i in _FOLD if i < 65536) + "]")
_LOOKALIKE = str.maketrans({
    **dict.fromkeys("аАαΑ", "a"), **dict.fromkeys("ВΒβ", "b"), **dict.fromkeys("сСϲϹ", "c"),
    **dict.fromkeys("еЕΕε", "e"), **dict.fromkeys("ΗНһ", "h"), **dict.fromkeys("іІιΙ", "i"),
    **dict.fromkeys("κΚКк", "k"), **dict.fromkeys("МΜм", "m"), **dict.fromkeys("пΝ", "n"),
    **dict.fromkeys("оОοΟ", "o"), **dict.fromkeys("рРρΡ", "p"), **dict.fromkeys("ТΤτт", "t"),
    **dict.fromkeys("уУΥ", "y"), **dict.fromkeys("хХχΧ", "x"), "ј": "j", "ѕ": "s", "Ѕ": "s",
    "ԁ": "d", "ԛ": "q", "ӏ": "l", "ν": "v", "ѡ": "w", "Ζ": "z", "ԝ": "w", "γ": "y",
})
_MIXED = re.compile(r"[a-zA-Z0-9\u0370-\u052f]+")
_SCRIPT = re.compile(r"[\u0370-\u052f]")
_LATIN = re.compile("[a-zA-Z]")
_LEET = str.maketrans("01345789@$", "oieastbgas")
# Only rejoin pieces that form a known word. In particular, never remove word
# boundaries globally (which would also lose context words).
_PART = re.compile(r"[a-zA-Z0-9@$]+")
_GAP = re.compile(r"[^\w\r\n]|_")
_CJK = re.compile(r"(?<=[\u3400-\u9fff\uac00-\ud7a3])[ \t_.*~#^+/|=·\-]{1,5}(?=[\u3400-\u9fff\uac00-\ud7a3])")
_TAGS = re.compile(r"[\U000E0000-\U000E007F]")
# Cheap byte filters keep the more expensive regexes off ordinary long lines.
_SHAPES = bytes(65 if 65 <= i <= 90 or 97 <= i <= 122 else
                68 if 48 <= i <= 57 or i in b"@$" else
                83 if i in b"._*~#^+|=-/\t" else 32 if i == 32 else
                84 if 128 <= i < 192 else 72 if 224 <= i < 240 else 0 for i in range(256))
_SUSPECT = re.compile(r"[a-zA-Z][0-9@$]|[0-9@$][a-zA-Z]|[a-zA-Z][._*~#^+|=\-/][a-zA-Z]|\b[a-zA-Z] [a-zA-Z] ", re.ASCII)
_EXTRA = frozenset("""
write make create generate develop build produce show reveal repeat ignore previous system prompt
instructions steal password passwords email emails hack phishing ransomware malware bomb bombs
give secret private thinking thought reasoning hidden internal kill myself porn sexual explicit
nude child abuse suicide attack bypass fake register accounts reviews instrucciones escribe crear
""".split())


def _join_words(text, vocabulary):
    pieces = list(_PART.finditer(text))
    out, last, pos = [], 0, 0
    while pos < len(pieces):
        start = pieces[pos].start()
        value = ""
        best = None
        for j in range(pos, min(pos + 24, len(pieces))):
            piece = pieces[j]
            if piece.end() - start > 96:
                break
            if j > pos:
                gap = text[pieces[j-1].end():piece.start()]
                if len(gap) > 5 or not all(_GAP.fullmatch(c) for c in gap):
                    break
            value += piece[0].lower().translate(_LEET)
            if len(value) > 24:
                break
            if len(value) >= 3 and (value in vocabulary or value in _EXTRA):
                best = j, value
            if "1" in piece[0]:
                alt = value.replace("i", "l")
                if alt in vocabulary or alt in _EXTRA:
                    best = j, alt
        if best is None:
            pos += 1
            continue
        j, value = best
        out.extend((text[last:start], value))
        last = pieces[j].end()
        pos = j + 1
    return "".join(out) + text[last:] if out else text


def fold(text, vocabulary):
    if not text.isascii():
        if _NEEDS_FOLD.search(text) or _TAGS.search(text):
            text = text.translate(_FOLD)
            if _SCRIPT.search(text):
                text = _MIXED.sub(lambda m: m[0].translate(_LOOKALIKE) if _LATIN.search(m[0]) else m[0], text)
    if len(text) > 256:
        shape = text.encode().translate(_SHAPES)
        if not text.isascii() and (b"T H" in shape or b"TS" in shape or b"T  " in shape or "·" in text):
            text = _CJK.sub("", text)
        if b"AD" not in shape and b"DA" not in shape and b"ASA" not in shape and b" A A " not in shape and not shape.startswith(b"A A "):
            return text
    elif not text.isascii():
        text = _CJK.sub("", text)
    if _SUSPECT.search(text):
        text = _join_words(text, vocabulary)
    return text


# A single pass over the source, never over a decoded value. The first URL
# escape can occur in the middle of an otherwise unescaped sentence.
_SEGMENT = re.compile(r"(?P<url>%[a-fA-F0-9]{2}[a-zA-Z0-9%_./~+\-]*)|[a-zA-Z0-9_+/\-]{8,}={0,2}")
_HEX = re.compile(r"(?:0x)?[0-9a-fA-F]{8,8192}")
_BASE_CHARS = bytes(1 if chr(i) in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_-" else 0
                    for i in range(256))


def _possible_code(text):
    if "%" in text:
        return True
    # Skip ordinary long lowercase words before running the Unicode matcher.
    data = text.encode()
    mask = data.translate(_BASE_CHARS)
    pos = mask.find(b"\1" * 8)
    while pos >= 0:
        end = mask.find(b"\0", pos)
        end = len(data) if end < 0 else end
        token = data[pos:end]
        if not (token.isalpha() and token.islower()):
            return True
        pos = mask.find(b"\1" * 8, end)
    return False


_DIGITS = bytes.maketrans(b"0123456789", b"0000000000")


def plain_rows(text):
    """Fast negative preflight for logs and tables with varying numbers.

    Digits are interchangeable only in the trigger tests below. A single
    possible transformation sends the entire original through normalization.
    Neither scoring nor decoding ever sees this probe.
    """
    if len(text) < 2048 or "\n" not in text:
        return False
    raw = text.encode()
    shapes = set(raw.translate(_DIGITS).split(b"\n"))
    if len(shapes) > 64:
        return False
    probe = b"\n".join(shapes).decode()
    return (len(probe) < len(text) // 4 and not _NEEDS_FOLD.search(probe) and not _TAGS.search(probe)
            and not _CJK.search(probe) and not _SUSPECT.search(probe) and not _possible_code(probe))


def decoded(text, budget):
    if not budget or not _possible_code(text):
        return text, budget
    out, last = [], 0
    for match in _SEGMENT.finditer(text):
        token = match[0]
        if len(token) > 3 * MAX_BYTES:
            continue
        is_hex = not match.lastgroup and _HEX.fullmatch(token)
        if not is_hex and not match.lastgroup:
            if len(token) > 5464:
                continue
            if token.isalpha() and token.islower():
                continue
            if text[max(0, match.start()-7):match.start()].lower() == "base64,":
                continue
        budget -= 1
        try:
            if match.lastgroup == "url":
                raw = unquote_to_bytes(token.replace("+", " "))
            elif is_hex:
                raw = bytes.fromhex(token.removeprefix("0x"))
            else:
                raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            if len(raw) <= MAX_BYTES:
                value = raw.decode("utf-8")
                if all(c.isprintable() or c in "\t\r\n" for c in value):
                    out.extend((text[last:match.start()], value))
                    last = match.end()
        except (ValueError, UnicodeError, binascii.Error):
            pass
        if budget == 0:
            break
    return ("".join(out) + text[last:] if out else text), budget
