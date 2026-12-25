"""Download the Chinese card data that extra-hand needs into data/."""

from __future__ import annotations

import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
YGOPRO_BASES = (
    "https://cdn.jsdelivr.net/gh/mycard/ygopro-database@master/locales/zh-CN/",
    "https://cdn02.moecube.com:444/ygopro-database/zh-CN/",
)
YGOCDB_URL = "https://ygocdb.com/api/v0/cards.zip"
TYPE_SPELL = 0x2
TYPE_TRAP = 0x4


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "extra-hand"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def download_ygopro(name: str) -> bytes:
    errors = []
    for base in YGOPRO_BASES:
        try:
            return download(base + name)
        except OSError as error:
            errors.append(f"{base}{name}: {error}")
    raise OSError("\n".join(errors))


def as_number(value: object) -> int:
    return value if isinstance(value, int) else 0


def build_cid_map(cards: dict, extra: dict) -> dict:
    result = {}
    for card in cards.values():
        cid = card.get("cid")
        if not cid:
            continue
        data = card.get("data") or {}
        card_type = data.get("type") or 0
        kind = 13 if card_type & TYPE_SPELL else 14 if card_type & TYPE_TRAP else 0
        result[str(cid)] = {
            "n": card.get("md_name") or card.get("sc_name") or card.get("cn_name") or "",
            "en": card.get("en_name") or "",
            "p": card.get("id") or 0,
            "k": kind,
            "lv": (data.get("level") or 0) & 0xFF,
            "atk": as_number(data.get("atk")),
            "def": as_number(data.get("def")),
        }
    for cid, entry in extra.items():
        result[cid] = {**result.get(cid, {}), **entry}
    return dict(sorted(result.items(), key=lambda item: int(item[0])))


def save(name: str, content: bytes) -> None:
    target = DATA_DIR / name
    partial = target.with_name(name + ".part")
    partial.write_bytes(content)
    partial.replace(target)
    print(f"{name}: {len(content) / 1024 / 1024:.1f} MB")


def main() -> int:
    try:
        cdb = download_ygopro("cards.cdb")
        if not cdb.startswith(b"SQLite format 3"):
            raise OSError("cards.cdb: 下载到的不是卡库文件")
        strings = download_ygopro("strings.conf")
        with zipfile.ZipFile(io.BytesIO(download(YGOCDB_URL))) as archive:
            cards = json.loads(archive.read("cards.json"))
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as error:
        print(f"下载失败，原来的数据没动：\n{error}", file=sys.stderr)
        return 1
    extra = json.loads((DATA_DIR / "extra_cids.json").read_text(encoding="utf-8"))
    cid_map = build_cid_map(cards, extra)
    save("cards.cdb", cdb)
    save("strings.conf", strings)
    save("cid_map.json", json.dumps(cid_map, ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
