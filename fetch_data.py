"""Download the card data that extra-hand needs into data/: every language, or only those named as arguments."""

from __future__ import annotations

import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

from md_mcp.carddb import card_file_name
from md_mcp.i18n import available_languages, load_catalog, tr

DATA_DIR = Path(__file__).resolve().parent / "data"
YGOPRO_BASES = (
    "https://cdn.jsdelivr.net/gh/mycard/ygopro-database@master/locales/",
    "https://cdn02.moecube.com:444/ygopro-database/",
)
YGOCDB_URL = "https://ygocdb.com/api/v0/cards.zip"
TYPE_SPELL = 0x2
TYPE_TRAP = 0x4


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "extra-hand"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def download_ygopro(locale: str, name: str) -> bytes:
    errors = []
    for base in YGOPRO_BASES:
        try:
            return download(f"{base}{locale}/{name}")
        except OSError as error:
            errors.append(f"{base}{locale}/{name}: {error}")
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


def card_locales(wanted: list[str]) -> dict[str, str]:
    """Language -> locale directory in the card database, for each language that has one."""
    locales = {lang: load_catalog(lang).get("meta", {}).get("card_data", "") for lang in available_languages()}
    unknown = [lang for lang in wanted if not locales.get(lang)]
    if unknown:
        raise SystemExit(f"usage: python fetch_data.py [{'] ['.join(lang for lang in locales if locales[lang])}]")
    return {lang: path for lang, path in locales.items() if path and (not wanted or lang in wanted)}


def main() -> int:
    files = {}
    try:
        for lang, path in card_locales(sys.argv[1:]).items():
            cdb = download_ygopro(path, "cards.cdb")
            if not cdb.startswith(b"SQLite format 3"):
                raise OSError(tr("fetch.not_a_database"))
            files[card_file_name("cards.cdb", lang)] = cdb
            files[card_file_name("strings.conf", lang)] = download_ygopro(path, "strings.conf")
        with zipfile.ZipFile(io.BytesIO(download(YGOCDB_URL))) as archive:
            cards = json.loads(archive.read("cards.json"))
    except (OSError, zipfile.BadZipFile, KeyError, ValueError) as error:
        print(tr("fetch.failed", error=error), file=sys.stderr)
        return 1
    extra = json.loads((DATA_DIR / "extra_cids.json").read_text(encoding="utf-8"))
    cid_map = build_cid_map(cards, extra)
    for name, content in files.items():
        save(name, content)
    save("cid_map.json", json.dumps(cid_map, ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
