"""Message catalogs: every sentence shown to the player or the model lives in locales/<lang>.json.

Run `python -m md_mcp.i18n` to list entries that still need translation.
"""

from __future__ import annotations

import ctypes
import json
import locale
import os
import string
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

LOCALES_DIR = Path(__file__).resolve().parent / "locales"
SOURCE_LANG = "zh"
DEFAULT_LANG = "en"
_LANG_CHINESE = 0x04


def available_languages() -> List[str]:
    found = sorted(p.stem for p in LOCALES_DIR.glob("*.json"))
    return [SOURCE_LANG] + [lang for lang in found if lang != SOURCE_LANG]


def load_catalog(lang: str) -> Dict[str, Dict[str, str]]:
    return json.loads((LOCALES_DIR / f"{lang}.json").read_text(encoding="utf-8"))


def _system_is_chinese() -> bool:
    if sys.platform == "win32":
        return ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == _LANG_CHINESE
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        if os.environ.get(name):
            return os.environ[name].lower().startswith("zh")
    return (locale.getlocale()[0] or "").lower().startswith("zh")


def pick_language() -> str:
    wanted = os.environ.get("EXTRA_HAND_LANG", "").strip().lower().replace("_", "-").split("-")[0]
    if wanted in available_languages():
        return wanted
    return SOURCE_LANG if _system_is_chinese() else DEFAULT_LANG


LANG = pick_language()
_CATALOGS = {lang: load_catalog(lang) for lang in dict.fromkeys((LANG, SOURCE_LANG))}


def tr(message_id: str, /, **values: Any) -> str:
    """Text of `section.name` in the chosen language; untranslated entries fall back to the source language."""
    section, _, name = message_id.partition(".")
    for catalog in _CATALOGS.values():
        text = catalog.get(section, {}).get(name)
        if not text:
            continue
        try:
            return text.format(**values) if values else text
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            continue
    return message_id


def placeholders(text: str) -> List[str]:
    return sorted(f"{name}:{spec}" for _, name, spec, _ in string.Formatter().parse(text) if name is not None)


def check_catalog(lang: str) -> Tuple[List[str], List[str], List[str]]:
    """Return (untranslated ids, ids unknown to the source catalog, ids whose placeholders differ)."""
    source, target = load_catalog(SOURCE_LANG), load_catalog(lang)
    missing, mismatched = [], []
    for section, entries in source.items():
        for name, text in entries.items():
            translated = target.get(section, {}).get(name)
            if not translated:
                missing.append(f"{section}.{name}")
                continue
            try:
                same = placeholders(translated) == placeholders(text)
            except ValueError:
                same = False
            if not same:
                mismatched.append(f"{section}.{name}")
    unknown = [f"{s}.{n}" for s, entries in target.items() for n in entries if n not in source.get(s, {})]
    return missing, unknown, mismatched


def main() -> int:
    failed = False
    for lang in sys.argv[1:] or available_languages():
        for title, ids in zip(("untranslated", "unknown", "placeholder mismatch"), check_catalog(lang)):
            print(f"{lang}: {len(ids)} {title}")
            for message_id in ids:
                print(f"  {message_id}")
            failed = failed or bool(ids)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
