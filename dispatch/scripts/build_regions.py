"""Rebuild server/regions.json offline from Unicode CLDR 32.0.1 (see server/UNICODE-LICENSE.txt)."""
import argparse
import json
from pathlib import Path
from xml.etree import ElementTree

# Keep the 249 ISO 3166-1 territories and XK. CLDR also names groups and special codes.
EXCLUDE = set("AC CP DG EA EU EZ IC QO TA UN ZZ".split())
# Project wording, including short names and name changes since CLDR 32.
LABELS = {
    "zh": {"CN": "中国大陆", "HK": "中国香港", "MK": "北马其顿", "MO": "中国澳门", "TW": "中国台湾"},
    "en": {"CN": "Mainland China", "HK": "Hong Kong, China", "MK": "North Macedonia", "MO": "Macao, China",
           "SZ": "Eswatini", "TR": "Türkiye", "TW": "Taiwan, China"},
    "ko": {"CN": "중국 본토", "HK": "중국 홍콩", "IM": "맨섬", "IO": "영국령 인도양 지역", "MK": "북마케도니아",
           "MO": "중국 마카오", "PN": "핏케언 제도", "RE": "레위니옹", "SZ": "에스와티니", "TF": "프랑스령 남방 지역",
           "TR": "튀르키예", "TW": "중국 대만"},
    "es": {"AX": "Islas Aland", "CG": "Congo", "CN": "China continental", "GG": "Guernesey", "HK": "Hong Kong, China",
           "MK": "Macedonia del Norte", "MO": "Macao, China", "SZ": "Esuatini", "TW": "Taiwán, China"},
    "ja": {"CN": "中国本土", "HK": "香港", "MK": "北マケドニア", "MO": "マカオ", "SZ": "エスワティニ"},
}


def generate(common):
    if 'cldrVersion CDATA #FIXED "32.0.1"' not in (common / "dtd/ldml.dtd").read_text(encoding="utf-8"):
        raise ValueError("Expected Unicode CLDR 32.0.1")
    table = {}
    for lang, labels in LABELS.items():
        root = ElementTree.parse(common / "main" / f"{lang}.xml")
        for node in root.findall("localeDisplayNames/territories/territory"):
            code = node.attrib["type"]
            if len(code) == 2 and code not in EXCLUDE and "alt" not in node.attrib:
                table.setdefault(code, {})[lang] = labels.get(code, node.text)
    if len(table) != 250 or any(row.keys() != LABELS.keys() or not all(row.values()) for row in table.values()):
        raise ValueError("Incomplete region names")
    rows = [f'"{code}": ' + json.dumps(table[code], ensure_ascii=False, separators=(",", ":")) for code in sorted(table)]
    return "{\n" + ",\n".join(rows) + "\n}\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("common", type=Path, nargs="?", default=Path("/usr/share/unicode/cldr/common"))
    target = Path(__file__).resolve().parents[1] / "server/regions.json"
    target.write_text(generate(parser.parse_args().common), encoding="utf-8")
