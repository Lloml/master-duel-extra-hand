"""Master Duel CID -> YGOPro cards.cdb card database, one file per language."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .constants import (
    ATTRIBUTE_NAMES,
    RACE_NAMES,
    TYPE_CONTINUOUS,
    TYPE_COUNTER,
    TYPE_EFFECT,
    TYPE_EQUIP,
    TYPE_FIELD,
    TYPE_FUSION,
    TYPE_LINK,
    TYPE_MONSTER,
    TYPE_NORMAL,
    TYPE_PENDULUM,
    TYPE_QUICKPLAY,
    TYPE_RITUAL,
    TYPE_SPELL,
    TYPE_SYNCHRO,
    TYPE_TRAP,
    TYPE_TUNER,
    TYPE_XYZ,
    TYPES_EXTRA_DECK,
)
from .i18n import LANG, SOURCE_LANG, available_languages, tr

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def card_file_name(name: str, lang: str) -> str:
    """cards.cdb -> cards.en.cdb; the source language keeps the plain name."""
    stem, suffix = name.split(".")
    return name if lang == SOURCE_LANG else f"{stem}.{lang}.{suffix}"


# YGOPro Link Marker bitmask stored in CardInfo.defense for Link Monsters
_LINK_MARKER_BITS: tuple[tuple[int, str], ...] = (
    (0x040, "↖"),
    (0x080, "↑"),
    (0x100, "↗"),
    (0x008, "←"),
    (0x020, "→"),
    (0x001, "↙"),
    (0x002, "↓"),
    (0x004, "↘"),
)


@dataclass
class CardInfo:
    code: int  # YGOPro password (8-digit) or negative cid if fallback-only
    name: str
    desc: str
    cid: int = 0  # Master Duel Konami card ID
    ot: int = 0
    alias: int = 0
    type: int = 0
    atk: int = 0
    defense: int = 0
    level: int = 0
    race: int = 0
    attribute: int = 0
    strings: List[str] = field(default_factory=list)

    @property
    def is_extra(self) -> bool:
        return bool(self.type & TYPES_EXTRA_DECK)

    @property
    def is_monster(self) -> bool:
        return bool(self.type & TYPE_MONSTER)

    @property
    def real_level(self) -> int:
        return self.level & 0xFF

    @property
    def lscale(self) -> int:
        return (self.level >> 24) & 0xFF if (self.type & TYPE_PENDULUM) else 0

    @property
    def rscale(self) -> int:
        return (self.level >> 16) & 0xFF if (self.type & TYPE_PENDULUM) else 0

    @property
    def link_markers(self) -> List[str]:
        if not (self.type & TYPE_LINK):
            return []
        mask = self.defense if isinstance(self.defense, int) and self.defense > 0 else 0
        return [arrow for bit, arrow in _LINK_MARKER_BITS if (mask & bit)]

    @property
    def link_arrows_str(self) -> str:
        return "".join(self.link_markers)

    def type_summary(self) -> str:
        if self.type & TYPE_MONSTER:
            parts = []
            if self.type & TYPE_FUSION:
                parts.append(tr("card.fusion"))
            if self.type & TYPE_SYNCHRO:
                parts.append(tr("card.synchro"))
            if self.type & TYPE_XYZ:
                parts.append(tr("card.xyz"))
            if self.type & TYPE_LINK:
                parts.append(tr("card.link"))
            if self.type & TYPE_RITUAL:
                parts.append(tr("card.ritual"))
            if self.type & TYPE_PENDULUM:
                parts.append(tr("card.pendulum"))
            if self.type & TYPE_TUNER:
                parts.append(tr("card.tuner"))
            if self.type & TYPE_NORMAL:
                parts.append(tr("card.normal"))
            elif self.type & TYPE_EFFECT:
                parts.append(tr("card.effect"))
            attr = ATTRIBUTE_NAMES.get(self.attribute, "")
            race = RACE_NAMES.get(self.race, "")
            if self.type & TYPE_LINK:
                arrows = self.link_arrows_str
                lv_label = f"LINK-{self.real_level}[{arrows}]" if arrows else f"LINK-{self.real_level}"
            elif self.type & TYPE_XYZ:
                lv_label = f"R{self.real_level}"
            else:
                lv_label = f"Lv{self.real_level}"
            if self.type & TYPE_PENDULUM:
                p_s = f"P{self.lscale}" if self.lscale == self.rscale else f"P{self.lscale}/{self.rscale}"
                lv_label = f"{lv_label} {p_s}"
            atk_s = "?" if self.atk < 0 else str(self.atk)
            def_s = "-" if (self.type & TYPE_LINK) else ("?" if self.defense < 0 else str(self.defense))
            return f"{'/'.join(parts) or tr('card.monster')} {attr}/{race} {lv_label} ATK:{atk_s} DEF:{def_s}"
        if self.type & TYPE_SPELL:
            sub = "normal"
            if self.type & TYPE_QUICKPLAY:
                sub = "quick"
            elif self.type & TYPE_CONTINUOUS:
                sub = "continuous"
            elif self.type & TYPE_EQUIP:
                sub = "equip"
            elif self.type & TYPE_FIELD:
                sub = "field"
            elif self.type & TYPE_RITUAL:
                sub = "ritual"
            return tr(f"card.spell_{sub}")
        if self.type & TYPE_TRAP:
            sub = "normal"
            if self.type & TYPE_CONTINUOUS:
                sub = "continuous"
            elif self.type & TYPE_COUNTER:
                sub = "counter"
            return tr(f"card.trap_{sub}")
        return tr("card.card")

    def full_detail(self) -> str:
        ids = f"cid={self.cid}" if self.cid else ""
        if self.code > 0:
            ids = f"{ids}, code={self.code}" if ids else f"code={self.code}"
        header = f"{self.name} ({ids}) | {self.type_summary()}"
        return f"{header}\n{self.desc.strip()}" if self.desc.strip() else header


class CardDB:
    """SQLite-backed card database with Master Duel cid <-> password index."""

    def __init__(
        self,
        cdb_path: Optional[str | os.PathLike] = None,
        cid_map_path: Optional[str | os.PathLike] = None,
        strings_path: Optional[str | os.PathLike] = None,
    ) -> None:
        self.cdb_path = Path(cdb_path) if cdb_path else DEFAULT_DATA_DIR / card_file_name("cards.cdb", LANG)
        self.cid_map_path = Path(cid_map_path) if cid_map_path else DEFAULT_DATA_DIR / "cid_map.json"
        self.strings_path = Path(strings_path) if strings_path else DEFAULT_DATA_DIR / card_file_name("strings.conf", LANG)

        self._conns: Dict[str, sqlite3.Connection] = {}  # chosen language first
        self._code_cache: Dict[int, Optional[CardInfo]] = {}
        self._cid_cache: Dict[int, Optional[CardInfo]] = {}
        self._cid_map: Dict[int, Dict[str, Any]] = {}
        self._pwd_to_cid: Dict[int, int] = {}
        self.sys_strings: Dict[int, str] = {}

        for lang in dict.fromkeys((LANG, *available_languages())):
            path = self.cdb_path if lang == LANG else self.cdb_path.with_name(card_file_name("cards.cdb", lang))
            if path.exists():
                self._conns[lang] = sqlite3.connect(str(path), check_same_thread=False)
        if self.cid_map_path.exists():
            self._load_cid_map()
        if self.strings_path.exists():
            self._load_strings()

    def close(self) -> None:
        for conn in self._conns.values():
            conn.close()
        self._conns.clear()

    def _load_cid_map(self) -> None:
        raw = json.loads(self.cid_map_path.read_text(encoding="utf-8"))
        for k, v in raw.items():
            try:
                cid = int(k)
            except ValueError:
                continue
            self._cid_map[cid] = v
            pwd = v.get("p")
            if isinstance(pwd, int) and pwd > 0 and pwd not in self._pwd_to_cid:
                self._pwd_to_cid[pwd] = cid

    def _load_strings(self) -> None:
        with open(self.strings_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line.startswith("!system "):
                    parts = line.split(" ", 2)
                    if len(parts) == 3:
                        try:
                            self.sys_strings[int(parts[1], 0)] = parts[2]
                        except ValueError:
                            pass

    def cid_to_password(self, cid: int) -> int:
        entry = self._cid_map.get(cid)
        if not entry:
            return 0
        pwd = entry.get("p")
        return pwd if isinstance(pwd, int) and pwd > 0 else 0

    def get_by_password(self, code: int) -> Optional[CardInfo]:
        if code <= 0:
            return None
        if code in self._code_cache:
            return self._code_cache[code]
        row = None
        for lang in dict.fromkeys((LANG, SOURCE_LANG)):
            if row is None and lang in self._conns:
                row = self._select_card(self._conns[lang], code)
        if not row:
            self._code_cache[code] = None
            return None
        info = CardInfo(
            code=row[0],
            cid=self._pwd_to_cid.get(row[0], 0),
            name=row[1] or f"#{code}",
            desc=row[2] or "",
            ot=row[3] or 0,
            alias=row[4] or 0,
            type=row[5] or 0,
            atk=row[6] or 0,
            defense=row[7] or 0,
            level=row[8] or 0,
            race=row[9] or 0,
            attribute=row[10] or 0,
            strings=[s or "" for s in row[11:27]],
        )
        self._code_cache[code] = info
        return info

    def _select_card(self, conn: sqlite3.Connection, code: int) -> Any:
        return conn.execute(
            """
            SELECT t.id, t.name, t.desc,
                   d.ot, d.alias, d.type, d.atk, d.def, d.level, d.race, d.attribute,
                   t.str1, t.str2, t.str3, t.str4, t.str5, t.str6, t.str7, t.str8,
                   t.str9, t.str10, t.str11, t.str12, t.str13, t.str14, t.str15, t.str16
            FROM texts t
            LEFT JOIN datas d ON t.id = d.id
            WHERE t.id = ?
            """,
            (code,),
        ).fetchone()

    def get_by_cid(self, cid: int) -> Optional[CardInfo]:
        if cid <= 0:
            return None
        if cid in self._cid_cache:
            return self._cid_cache[cid]
        entry = self._cid_map.get(cid)
        if entry:
            pwd = entry.get("p") or 0
            if pwd > 0:
                info = self.get_by_password(pwd)
                if info is not None:
                    if info.cid != cid:
                        info = CardInfo(
                            code=info.code,
                            name=info.name,
                            desc=info.desc,
                            cid=cid,
                            ot=info.ot,
                            alias=info.alias,
                            type=info.type,
                            atk=info.atk,
                            defense=info.defense,
                            level=info.level,
                            race=info.race,
                            attribute=info.attribute,
                            strings=info.strings,
                        )
                    self._cid_cache[cid] = info
                    return info
            # Fallback when card isn't in cards.cdb yet (e.g. brand-new MD card or token)
            kind = int(entry.get("k") or 0)
            ctype = TYPE_SPELL if kind == 13 else (TYPE_TRAP if kind == 14 else TYPE_MONSTER)
            info = CardInfo(
                code=pwd,
                cid=cid,
                name=(entry.get(LANG) or entry.get("n") or f"MD#{cid}").replace("\xa0", " "),
                desc=entry.get("desc") or "",
                type=ctype,
                atk=(-2 if entry.get("atk") == "?" else int(entry.get("atk") or 0)),
                defense=(-2 if entry.get("def") == "?" else int(entry.get("def") or 0)),
                level=int(entry.get("lv") or 0),
            )
            self._cid_cache[cid] = info
            return info
        self._cid_cache[cid] = None
        return None

    def name_by_cid(self, cid: int) -> str:
        if cid <= 0:
            return tr("card.unknown")
        info = self.get_by_cid(cid)
        if info:
            return info.name
        return tr("card.number", cid=cid)

    def en_name_by_cid(self, cid: int) -> str:
        """Return English card name from self._cid_map if available, otherwise '' (never None)."""
        if cid <= 0:
            return ""
        entry = self._cid_map.get(cid)
        if not isinstance(entry, dict):
            return ""
        for key in ("en", "en_name", "name_en", "enName", "english"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.replace("\xa0", " ").strip()
        # Current cid_map.json stores localized names under key "n"; return it only if ASCII-only
        name_val = entry.get("n")
        if isinstance(name_val, str) and name_val.strip():
            cleaned = name_val.replace("\xa0", " ").strip()
            if cleaned.isascii():
                return cleaned
        return ""

    def find_names(self, text: str, limit: int, exact: bool = False) -> List[Tuple[int, str]]:
        """(password, name) rows from the first language, chosen one first, that has a matching card name."""
        condition, value = ("name = ?", text) if exact else ("name LIKE ?", f"%{text}%")
        for conn in self._conns.values():
            rows = conn.execute(f"SELECT id, name FROM texts WHERE {condition} LIMIT ?", (value, limit)).fetchall()
            if rows:
                return rows
        return []

    def name_in(self, lang: str, cid: int) -> str:
        """Card name in a given language, or '' if that language's data has not been downloaded."""
        conn, code = self._conns.get(lang), self.cid_to_password(cid)
        row = conn.execute("SELECT name FROM texts WHERE id = ?", (code,)).fetchone() if conn and code else None
        return row[0] if row else ""

    def search(self, keyword: str, limit: int = 10) -> List[CardInfo]:
        kw = keyword.strip()
        if not kw:
            return []
        # Direct numeric lookup: try MD cid first, then YGOPro password
        if kw.isdigit():
            num = int(kw)
            by_cid = self.get_by_cid(num)
            if by_cid:
                return [by_cid]
            by_pwd = self.get_by_password(num)
            if by_pwd:
                return [by_pwd]

        out: List[CardInfo] = []
        seen_codes = set()
        if self._conns:
            rows = [(code,) for code, _name in self.find_names(kw, limit)]
            if len(rows) < limit and LANG in self._conns:
                more = self._conns[LANG].execute(
                    "SELECT id FROM texts WHERE desc LIKE ? LIMIT ?",
                    (f"%{kw}%", limit - len(rows)),
                ).fetchall()
                rows.extend(more)
            for (code,) in rows:
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                info = self.get_by_password(code)
                if info:
                    out.append(info)
        if not out:
            kw_low = kw.lower()
            for cid, entry in self._cid_map.items():
                if kw_low in (entry.get("n") or "").lower() or kw_low in (entry.get("en") or "").lower():
                    info = self.get_by_cid(cid)
                    if info:
                        out.append(info)
                        if len(out) >= limit:
                            break
        return out
