"""Read-only account deck/collection/banlist inspection & live Deck Editor automation.

Supports:
- Account summary (gems, CP, owned card count, all decks, active regulation rules)
  via YgomSystem.Utility.ClientWork.s_data from ANY screen.
- In-memory active-language card name index via YgomGame.Card.Content.s_instance
  paired with Chinese CardDB so card queries work across Chinese names, active-language
  game names, Konami CIDs, and 8-digit YGOPro passwords.
- Regulation banlist lookup and full deck legality + craft-cost auditing.
- Live DeckEditViewController2 reading (main/extra deck cards, search box, show-unowned
  toggle, visible CardStrip grid, selected DetailView craft/dismantle availability).
- Pointer-verified Win32 Deck Editor automation (open_deck, search, clear_search,
  toggle_unowned, add_card, remove_card, clear_illegal, select_card, craft_card,
  dismantle_card, save, exit).
"""

from __future__ import annotations

import re
import struct
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .actuator import IS_WINDOWS, MasterDuelActuator, _vp_center
from .carddb import CardDB, CardInfo
from .compact_view import short_card_type
from .constants import TYPE_MONSTER, TYPE_SPELL, TYPE_TRAP
from .i18n import LANG, tr
from .il2cpp import OwnedContext, OwnedRef
from .reader import MasterDuelReader
from .screen import send_custom_input
from .ui_tree import button_has, go_from_component, go_is_active, go_name

# ----------------------------------------------------------------------
# Constants & Rarity / Regulation Helpers
# ----------------------------------------------------------------------

RARITY_ID_TO_NAME: Dict[int, str] = {
    1: "N",
    2: "R",
    3: "SR",
    4: "UR",
}

RARITY_NAME_TO_ID: Dict[str, int] = {
    "N": 1,
    "R": 2,
    "SR": 3,
    "UR": 4,
}

DEFAULT_CRAFT_COST: int = 30
DEFAULT_DISMANTLE_RETURN: Dict[int, int] = {
    1: 10,  # Normal / Basic
    2: 15,  # Glossy / Shine
    3: 30,  # Royal / Prism
}

FINISH_ID_TO_NAME: Dict[int, str] = {
    1: "basic",
    2: "glossy",
    3: "royal",
}

FINISH_LABELS: Dict[int, str] = {
    1: tr("deck.finish_basic"),
    2: tr("deck.finish_glossy"),
    3: tr("deck.finish_royal"),
}

_CRAFT_SHOP_FORBIDDEN_KEYS: Tuple[str, ...] = (
    "shop",
    "store",
    "go to",
    "goto",
    "draw",
    "buy",
    "前往",
    "商店",
    "抽包",
    "卡包",
    "购买",
    "去商店",
    "ショップ",
    "パック",
)

# Also meant to catch "Open Packs", "Purchased", "Boosters"
_CRAFT_SHOP_FORBIDDEN_PARTS: Tuple[str, ...] = ("open pack", "purchase", "boost")

_CRAFT_SAFE_DISMISS_KEYS: Tuple[str, ...] = (
    "close",
    "later",
    "cancel",
    "back",
    "no",
    "not now",
    "skip",
    "dismiss",
    "backshortcut",
    "关闭",
    "稍后",
    "以后",
    "取消",
    "返回",
    "否",
    "跳过",
    "閉じる",
    "あとで",
)

_CRAFT_OK_KEYS: Tuple[str, ...] = (
    "ok",
    "confirm",
    "yes",
    "确认",
    "确定",
    "好",
    "はい",
)

_CRAFT_NON_CONFIRM_BTN_KEYS: Tuple[str, ...] = (
    "cancel",
    "取消",
    "boost",
    "plus",
    "minus",
    "increment",
    "decrement",
    "target",
    "exchange",
    "switch",
    "close",
    "关闭",
    "shop",
    "商店",
    "前往",
    "抽包",
)

DEFAULT_REGULATION_ID: int = 1065

_REGULATION_LABELS: Dict[str, str] = {
    "IDS_CARDMENU_REGULATION_NORMAL": tr("deck.reg_standard"),
    "IDS_CARDMENU_REGULATION_UNLIMITED": tr("deck.reg_unlimited"),
    "IDS_REGULATION_FUSION": tr("deck.reg_fusion"),
    "IDS_REGULATION_SYNCHRO": tr("deck.reg_synchro"),
    "IDS_REGULATION_XYZ": tr("deck.reg_xyz"),
    "IDS_REGULATION_LINK": tr("deck.reg_link"),
}

_PTR_MIN = 0x10000
_PTR_MAX = 0x7FFFFFFFFFFF
_READ_MANY_BATCH = 128

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _valid_ptr(p: int) -> bool:
    return _PTR_MIN < p < _PTR_MAX and (p & 7) == 0


def _rarity_label(rarity_id: int) -> str:
    return RARITY_ID_TO_NAME.get(rarity_id, "")


def _banlist_tag(limit: int) -> str:
    if limit <= 0:
        return tr("deck.limit_forbidden")
    if limit == 1:
        return tr("deck.limit_one")
    if limit == 2:
        return tr("deck.limit_two")
    return ""


def _reg_display_name(reg_id: int, rule_key: str = "") -> str:
    if rule_key in _REGULATION_LABELS:
        return f"{_REGULATION_LABELS[rule_key]} ({reg_id})"
    if rule_key:
        short = rule_key.replace("IDS_CARDMENU_REGULATION_", "").replace("IDS_REGULATION_", "")
        return f"{short} ({reg_id})"
    return tr("deck.reg_number", reg_id=reg_id)


def _card_category(info: Optional[CardInfo], section: str = "main") -> str:
    if section == "extra":
        return "extra"
    if info is None:
        return "monster"
    if info.is_extra:
        return "extra"
    if info.type & TYPE_SPELL:
        return "spell"
    if info.type & TYPE_TRAP:
        return "trap"
    if info.type & TYPE_MONSTER:
        return "monster"
    return "monster"


def _fmt_card_display(cn_name: str, game_name: str, game_lang: str) -> str:
    if not game_name:
        return cn_name
    if game_lang.lower().startswith(LANG) or game_name == cn_name:
        return cn_name
    return f"{cn_name} [{game_name}]"


# ----------------------------------------------------------------------
# Dataclasses
# ----------------------------------------------------------------------


@dataclass
class DeckMeta:
    deck_id: int
    name: str
    regulation_id: int = DEFAULT_REGULATION_ID
    is_main: bool = False
    status: int = 0
    created_ts: int = 0
    edited_ts: int = 0
    cached_main_count: Optional[int] = None
    cached_extra_count: Optional[int] = None
    illegal_count: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "deck_id": self.deck_id,
            "name": self.name,
            "regulation_id": self.regulation_id,
            "is_main": self.is_main,
            "status": self.status,
            "created_ts": self.created_ts,
            "edited_ts": self.edited_ts,
            "cached_main_count": self.cached_main_count,
            "cached_extra_count": self.cached_extra_count,
            "illegal_count": self.illegal_count,
        }


@dataclass
class AccountDeckSummary:
    connected: bool = False
    pid: Optional[int] = None
    game_lang: str = ""
    gems_free: int = 0
    gems_paid: int = 0
    cp: Dict[str, int] = field(default_factory=lambda: {"N": 0, "R": 0, "SR": 0, "UR": 0})
    owned_unique_cards: int = 0
    main_deck_id: int = 0
    deck_count: int = 0
    deck_max: int = 0
    decks: List[DeckMeta] = field(default_factory=list)
    regulations: Dict[int, str] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "pid": self.pid,
            "game_lang": self.game_lang,
            "gems_free": self.gems_free,
            "gems_paid": self.gems_paid,
            "gems_total": self.gems_free + self.gems_paid,
            "cp": dict(self.cp),
            "owned_unique_cards": self.owned_unique_cards,
            "main_deck_id": self.main_deck_id,
            "deck_count": self.deck_count,
            "deck_max": self.deck_max,
            "decks": [d.to_dict() for d in self.decks],
            "regulations": {str(k): v for k, v in self.regulations.items()},
            "error": self.error,
        }


@dataclass
class RegulationRules:
    reg_id: int = DEFAULT_REGULATION_ID
    rule_name: str = ""
    forbidden: Set[int] = field(default_factory=set)
    limited: Set[int] = field(default_factory=set)
    semi_limited: Set[int] = field(default_factory=set)
    unlimited: Set[int] = field(default_factory=set)

    def limit_for(self, cid: int) -> int:
        if cid in self.forbidden:
            return 0
        if cid in self.limited:
            return 1
        if cid in self.semi_limited:
            return 2
        return 3

    def tag_for(self, cid: int) -> str:
        return _banlist_tag(self.limit_for(cid))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reg_id": self.reg_id,
            "rule_name": self.rule_name,
            "forbidden_count": len(self.forbidden),
            "limited_count": len(self.limited),
            "semi_limited_count": len(self.semi_limited),
            "forbidden": sorted(self.forbidden),
            "limited": sorted(self.limited),
            "semi_limited": sorted(self.semi_limited),
        }


@dataclass
class DeckAudit:
    reg_id: int = DEFAULT_REGULATION_ID
    main_count: int = 0
    extra_count: int = 0
    is_legal: bool = True
    issues: List[str] = field(default_factory=list)
    illegal_cids: Dict[int, int] = field(default_factory=dict)
    banlist_excess_cids: Dict[int, int] = field(default_factory=dict)
    missing_cids: Dict[int, int] = field(default_factory=dict)
    craft_cost: Dict[str, int] = field(
        default_factory=lambda: {"N": 0, "R": 0, "SR": 0, "UR": 0}
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reg_id": self.reg_id,
            "main_count": self.main_count,
            "extra_count": self.extra_count,
            "is_legal": self.is_legal,
            "issues": list(self.issues),
            "illegal_cids": {str(k): v for k, v in self.illegal_cids.items()},
            "banlist_excess_cids": {str(k): v for k, v in self.banlist_excess_cids.items()},
            "missing_cids": {str(k): v for k, v in self.missing_cids.items()},
            "craft_cost": dict(self.craft_cost),
        }


@dataclass
class DeckCardEntry:
    cid: int
    count: int
    cn_name: str
    game_name: str = ""
    rarity: str = ""
    rarity_id: int = 0
    owned: int = 0
    limit: int = 3
    banlist_tag: str = ""
    category: str = "monster"
    section: str = "main"
    type_short: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cid": self.cid,
            "count": self.count,
            "cn_name": self.cn_name,
            "game_name": self.game_name,
            "rarity": self.rarity,
            "rarity_id": self.rarity_id,
            "owned": self.owned,
            "limit": self.limit,
            "banlist_tag": self.banlist_tag,
            "category": self.category,
            "section": self.section,
            "type_short": self.type_short,
        }


@dataclass
class DeckDetailResult:
    ok: bool = False
    deck_id: int = 0
    name: str = ""
    regulation_id: int = DEFAULT_REGULATION_ID
    source: str = ""  # "live_editor" | "client_work" | "meta_only"
    game_lang: str = ""
    cards_loaded: bool = False
    main_cards: List[DeckCardEntry] = field(default_factory=list)
    extra_cards: List[DeckCardEntry] = field(default_factory=list)
    audit: Optional[DeckAudit] = None
    message: str = ""
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "deck_id": self.deck_id,
            "name": self.name,
            "regulation_id": self.regulation_id,
            "source": self.source,
            "game_lang": self.game_lang,
            "cards_loaded": self.cards_loaded,
            "main_count": sum(c.count for c in self.main_cards),
            "extra_count": sum(c.count for c in self.extra_cards),
            "main_cards": [c.to_dict() for c in self.main_cards],
            "extra_cards": [c.to_dict() for c in self.extra_cards],
            "audit": self.audit.to_dict() if self.audit else None,
            "message": self.message,
            "error": self.error,
        }


@dataclass
class OwnedCardInfo:
    cid: int
    cn_name: str
    game_name: str = ""
    rarity: str = ""
    rarity_id: int = 0
    total_owned: int = 0
    dismantleable: int = 0
    normal: int = 0
    glossy: int = 0
    royal: int = 0
    locked_total: int = 0
    limit: int = 3
    banlist_tag: str = ""
    craft_cost: int = DEFAULT_CRAFT_COST
    dismantle_return: int = 10
    type_short: str = ""
    password: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cid": self.cid,
            "cn_name": self.cn_name,
            "game_name": self.game_name,
            "rarity": self.rarity,
            "rarity_id": self.rarity_id,
            "total_owned": self.total_owned,
            "dismantleable": self.dismantleable,
            "normal": self.normal,
            "glossy": self.glossy,
            "royal": self.royal,
            "locked_total": self.locked_total,
            "limit": self.limit,
            "banlist_tag": self.banlist_tag,
            "craft_cost": self.craft_cost,
            "dismantle_return": self.dismantle_return,
            "type_short": self.type_short,
            "password": self.password,
        }


@dataclass
class InventorySearchResult:
    ok: bool = False
    query: str = ""
    game_lang: str = ""
    total_matches: int = 0
    items: List[OwnedCardInfo] = field(default_factory=list)
    cp: Dict[str, int] = field(default_factory=lambda: {"N": 0, "R": 0, "SR": 0, "UR": 0})
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "query": self.query,
            "game_lang": self.game_lang,
            "total_matches": self.total_matches,
            "items": [it.to_dict() for it in self.items],
            "cp": dict(self.cp),
            "error": self.error,
        }


@dataclass
class CardCheckItem:
    query: str
    found: bool
    cid: int = 0
    cn_name: str = ""
    game_name: str = ""
    rarity: str = ""
    rarity_id: int = 0
    owned: int = 0
    dismantleable: int = 0
    limit: int = 3
    banlist_tag: str = ""
    craft_cost: int = DEFAULT_CRAFT_COST
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "query": self.query,
            "found": self.found,
            "cid": self.cid,
            "cn_name": self.cn_name,
            "game_name": self.game_name,
            "rarity": self.rarity,
            "rarity_id": self.rarity_id,
            "owned": self.owned,
            "dismantleable": self.dismantleable,
            "limit": self.limit,
            "banlist_tag": self.banlist_tag,
            "craft_cost": self.craft_cost,
            "error": self.error,
        }


@dataclass
class VisibleCollectionCard:
    index: int
    cid: int
    cn_name: str
    game_name: str = ""
    rarity: str = ""
    rarity_id: int = 0
    owned: int = 0
    limit: int = 3
    banlist_tag: str = ""
    x: float = 0.0
    y: float = 0.0
    btn_ptr: int = 0
    btn_ref: Optional[OwnedRef] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "cid": self.cid,
            "cn_name": self.cn_name,
            "game_name": self.game_name,
            "rarity": self.rarity,
            "rarity_id": self.rarity_id,
            "owned": self.owned,
            "limit": self.limit,
            "banlist_tag": self.banlist_tag,
            "x": round(self.x, 1),
            "y": round(self.y, 1),
        }


@dataclass
class SelectedCardDetail:
    cid: int = 0
    cn_name: str = ""
    game_name: str = ""
    rarity: str = ""
    rarity_id: int = 0
    owned: int = 0
    dismantleable: int = 0
    limit: int = 3
    banlist_tag: str = ""
    can_add: bool = False
    can_remove: bool = False
    can_craft: bool = False
    can_dismantle: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cid": self.cid,
            "cn_name": self.cn_name,
            "game_name": self.game_name,
            "rarity": self.rarity,
            "rarity_id": self.rarity_id,
            "owned": self.owned,
            "dismantleable": self.dismantleable,
            "limit": self.limit,
            "banlist_tag": self.banlist_tag,
            "can_add": self.can_add,
            "can_remove": self.can_remove,
            "can_craft": self.can_craft,
            "can_dismantle": self.can_dismantle,
        }


@dataclass
class DeckEditorState:
    ok: bool = False
    in_editor: bool = False
    top_view: str = ""
    game_lang: str = ""
    deck_id: int = 0
    deck_name: str = ""
    regulation_id: int = DEFAULT_REGULATION_ID
    main_count: int = 0
    extra_count: int = 0
    main_cards: List[DeckCardEntry] = field(default_factory=list)
    extra_cards: List[DeckCardEntry] = field(default_factory=list)
    audit: Optional[DeckAudit] = None
    search_keyword: str = ""
    show_unowned: Optional[bool] = None
    visible_collection: List[VisibleCollectionCard] = field(default_factory=list)
    selected_card: Optional[SelectedCardDetail] = None
    cp: Dict[str, int] = field(default_factory=lambda: {"N": 0, "R": 0, "SR": 0, "UR": 0})
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "in_editor": self.in_editor,
            "top_view": self.top_view,
            "game_lang": self.game_lang,
            "deck_id": self.deck_id,
            "deck_name": self.deck_name,
            "regulation_id": self.regulation_id,
            "main_count": self.main_count,
            "extra_count": self.extra_count,
            "main_cards": [c.to_dict() for c in self.main_cards],
            "extra_cards": [c.to_dict() for c in self.extra_cards],
            "audit": self.audit.to_dict() if self.audit else None,
            "search_keyword": self.search_keyword,
            "show_unowned": self.show_unowned,
            "visible_collection": [c.to_dict() for c in self.visible_collection],
            "selected_card": self.selected_card.to_dict() if self.selected_card else None,
            "cp": dict(self.cp),
            "error": self.error,
        }


@dataclass
class DeckActionResult:
    ok: bool
    action: str
    message: str
    dry_run: bool = False
    steps: List[str] = field(default_factory=list)
    details: Dict[str, Any] = field(default_factory=dict)
    editor_state: Optional[DeckEditorState] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "message": self.message,
            "dry_run": self.dry_run,
            "steps": list(self.steps),
            "details": dict(self.details),
            "editor_state": self.editor_state.to_dict() if self.editor_state else None,
        }


# ----------------------------------------------------------------------
# Low-level IL2CPP Bulk Memory Helpers
# ----------------------------------------------------------------------


def _read_many_chunked(
    ctx: OwnedContext, ranges: List[Tuple[int, int]]
) -> List[bytes]:
    out: List[bytes] = []
    for i in range(0, len(ranges), _READ_MANY_BATCH):
        out.extend(_read_many_edge_safe(ctx, ranges[i : i + _READ_MANY_BATCH]))
    return out


def _read_many_edge_safe(
    ctx: OwnedContext, ranges: List[Tuple[int, int]]
) -> List[bytes]:
    try:
        return ctx.memory.read_many(ranges)
    except RuntimeError:
        if len(ranges) > 1:
            mid = len(ranges) // 2
            return _read_many_edge_safe(ctx, ranges[:mid]) + _read_many_edge_safe(ctx, ranges[mid:])
        addr, size = ranges[0]
        in_page = 4096 - addr % 4096
        if in_page >= size:
            raise
        return [ctx.memory.read(addr, in_page).ljust(size, b"\0")]


def _read_str_int_dict_fast(
    ctx: OwnedContext, dict_ref: Any, fallback_limit: int = 20000
) -> Dict[int, int]:
    """Fast bulk reader for Dictionary<string, object> where keys are numeric strings and values are boxed ints."""
    if not isinstance(dict_ref, OwnedRef):
        return {}
    try:
        count = dict_ref.try_any("_count", "count")
        entries = dict_ref.try_any("_entries", "entries")
        if not isinstance(count, int) or count <= 0 or not isinstance(entries, OwnedRef):
            return {}
        arr_len = entries.array_len()
        cap = min(count, arr_len)
        stride = ctx.i32(entries.k + 260)
        if stride != 24 or cap <= 0:
            raise RuntimeError("non-standard entry stride")

        raw = ctx.memory.read(entries.a + 32, cap * stride)
        key_ptrs: List[int] = []
        val_ptrs: List[int] = []
        for i in range(cap):
            hc, _nxt, kp, vp = struct.unpack_from("<iiQQ", raw, i * stride)
            if hc >= 0 and _valid_ptr(kp) and _valid_ptr(vp):
                key_ptrs.append(kp)
                val_ptrs.append(vp)

        if not key_ptrs:
            return {}

        # Detect whether boxed value is Int64 or Int32 from first valid element
        v_cls = ctx.name(ctx.ptr(val_ptrs[0]))
        val_fmt = "<q" if "Int64" in v_cls else "<i"
        val_len = 8 if val_fmt == "<q" else 4

        ranges = [(kp + 16, 24) for kp in key_ptrs] + [
            (vp + 16, val_len) for vp in val_ptrs
        ]
        blobs = _read_many_chunked(ctx, ranges)
        n = len(key_ptrs)
        result: Dict[int, int] = {}
        for i in range(n):
            kb = blobs[i]
            slen = struct.unpack_from("<i", kb, 0)[0]
            if 0 < slen <= 10:
                ks = kb[4 : 4 + slen * 2].decode("utf-16-le", errors="ignore")
                if ks.isdigit():
                    result[int(ks)] = int(struct.unpack_from(val_fmt, blobs[n + i], 0)[0])
        return result
    except Exception:
        # Safe fallback via standard reflection
        raw_d = dict_ref.as_dict(fallback_limit)
        out: Dict[int, int] = {}
        for k, v in raw_d.items():
            if isinstance(k, str) and k.isdigit() and isinstance(v, int):
                out[int(k)] = v
        return out


def _read_cards_have_fast(
    ctx: OwnedContext, have_ref: Any
) -> Dict[int, Dict[str, int]]:
    """Fast bulk reader for ClientWork.s_data['Cards']['have'] (~2700+ cards)."""
    if not isinstance(have_ref, OwnedRef):
        return {}
    try:
        count = have_ref.try_any("_count", "count")
        entries = have_ref.try_any("_entries", "entries")
        if not isinstance(count, int) or count <= 0 or not isinstance(entries, OwnedRef):
            return {}
        arr_len = entries.array_len()
        cap = min(count, arr_len)
        stride = ctx.i32(entries.k + 260)
        if stride != 24 or cap <= 0:
            raise RuntimeError("non-standard outer entry stride")

        raw = ctx.memory.read(entries.a + 32, cap * stride)
        outer_k: List[int] = []
        outer_v: List[int] = []
        for i in range(cap):
            hc, _nxt, kp, vp = struct.unpack_from("<iiQQ", raw, i * stride)
            if hc >= 0 and _valid_ptr(kp) and _valid_ptr(vp):
                outer_k.append(kp)
                outer_v.append(vp)
        if not outer_k:
            return {}

        # Verify inner dict field offsets dynamically from first inner dictionary
        inner0_k = ctx.ptr(outer_v[0])
        inner_fields = {f["name"]: f["offset"] for f in ctx.get_fields(inner0_k)}
        off_entries = inner_fields.get("_entries", inner_fields.get("entries"))
        off_count = inner_fields.get("_count", inner_fields.get("count"))
        if off_entries is None or off_count is None:
            raise RuntimeError("inner dict fields missing")

        hdr_lo = min(off_entries, off_count)
        hdr_hi = max(off_entries + 8, off_count + 4)
        hdr_len = hdr_hi - hdr_lo

        # Batch 1: read outer cid strings + inner dict headers
        ranges1 = [(kp + 16, 24) for kp in outer_k] + [
            (vp + hdr_lo, hdr_len) for vp in outer_v
        ]
        blobs1 = _read_many_chunked(ctx, ranges1)
        n = len(outer_k)

        card_ids: List[int] = []
        inner_entry_ranges: List[Tuple[int, int]] = []
        inner_counts: List[int] = []
        for i in range(n):
            kb = blobs1[i]
            slen = struct.unpack_from("<i", kb, 0)[0]
            if not (0 < slen <= 10):
                continue
            ks = kb[4 : 4 + slen * 2].decode("utf-16-le", errors="ignore")
            if not ks.isdigit():
                continue
            hb = blobs1[n + i]
            ep = struct.unpack_from("<Q", hb, off_entries - hdr_lo)[0]
            ic = struct.unpack_from("<i", hb, off_count - hdr_lo)[0]
            if _valid_ptr(ep) and 0 < ic <= 32:
                card_ids.append(int(ks))
                inner_entry_ranges.append((ep + 32, ic * 24))
                inner_counts.append(ic)

        if not card_ids:
            return {}

        # Batch 2: read all inner Entry[] arrays
        entry_blobs = _read_many_chunked(ctx, inner_entry_ranges)

        # Collect unique string pointers & all (card_idx, key_ptr, val_ptr) triples
        triples: List[Tuple[int, int, int]] = []
        uniq_kptrs: Dict[int, int] = {}
        kptr_list: List[int] = []
        vptr_list: List[int] = []
        first_vptr = 0
        for ci, (eb, ic) in enumerate(zip(entry_blobs, inner_counts)):
            for j in range(ic):
                hc, _nxt, kp, vp = struct.unpack_from("<iiQQ", eb, j * 24)
                if hc >= 0 and _valid_ptr(kp) and _valid_ptr(vp):
                    if kp not in uniq_kptrs:
                        uniq_kptrs[kp] = len(kptr_list)
                        kptr_list.append(kp)
                    v_idx = len(vptr_list)
                    vptr_list.append(vp)
                    if not first_vptr:
                        first_vptr = vp
                    triples.append((ci, uniq_kptrs[kp], v_idx))

        if not first_vptr:
            return {}

        v_cls = ctx.name(ctx.ptr(first_vptr))
        val_fmt = "<q" if "Int64" in v_cls else "<i"
        val_len = 8 if val_fmt == "<q" else 4

        # Batch 3: read unique inner key strings (<= 10 chars -> 24 bytes) + boxed values
        ranges3 = [(kp + 16, 24) for kp in kptr_list] + [
            (vp + 16, val_len) for vp in vptr_list
        ]
        blobs3 = _read_many_chunked(ctx, ranges3)
        nk = len(kptr_list)

        decoded_keys: List[str] = []
        for i in range(nk):
            kb = blobs3[i]
            slen = struct.unpack_from("<i", kb, 0)[0]
            if 0 < slen <= 10:
                decoded_keys.append(kb[4 : 4 + slen * 2].decode("utf-16-le", errors="ignore"))
            else:
                decoded_keys.append("")

        out: Dict[int, Dict[str, int]] = {cid: {} for cid in card_ids}
        for ci, ki, vi in triples:
            kname = decoded_keys[ki]
            if not kname:
                continue
            val = int(struct.unpack_from(val_fmt, blobs3[nk + vi], 0)[0])
            out[card_ids[ci]][kname] = val
        return out
    except Exception:
        # Safe fallback via standard reflection
        raw_outer = have_ref.as_dict(10000)
        out_fb: Dict[int, Dict[str, int]] = {}
        for k, v in raw_outer.items():
            if not (isinstance(k, str) and k.isdigit() and isinstance(v, OwnedRef)):
                continue
            inner = v.as_dict(20)
            out_fb[int(k)] = {
                str(ik): int(iv)
                for ik, iv in inner.items()
                if isinstance(iv, int)
            }
        return out_fb


def _find_card_strip_on_go(ctx: OwnedContext, ngo: int) -> Optional[OwnedRef]:
    """Locate YgomGame.Deck.CardStrip component on a native GameObject*."""
    if not _valid_ptr(ngo) or not go_is_active(ctx, ngo):
        return None
    try:
        arr = ctx.ptr(ngo + 0x20)
        cnt = ctx.ptr(ngo + 0x30) & 0xFFFFFFFF
        if cnt == 0 or cnt > 64 or not _valid_ptr(arr):
            return None
        for i in range(cnt):
            cp = ctx.ptr(arr + i * 16 + 8)
            if not _valid_ptr(cp):
                continue
            h = ctx.ptr(cp + 0x18)
            if not _valid_ptr(h):
                continue
            mp = ctx.ptr(h)
            if not _valid_ptr(mp):
                continue
            k = ctx.ptr(mp)
            if not _valid_ptr(k):
                continue
            if "CardStrip" in ctx.name(k):
                return OwnedRef(ctx, mp, k)
    except Exception:
        return None
    return None


def _craft_widget_button(widget: Any) -> Optional[OwnedRef]:
    """Extract SelectionButton from CraftButtonWidget (or return directly if already SelectionButton)."""
    if not isinstance(widget, OwnedRef):
        return None
    if "SelectionButton" in widget.class_name():
        return widget
    btn = widget.try_get("m_Button")
    if isinstance(btn, OwnedRef):
        return btn
    return None


def _craft_widget_interactable(ctx: OwnedContext, widget: Any) -> bool:
    """True when CraftButtonWidget is visible, unlocked, enabled, and interactable."""
    if not isinstance(widget, OwnedRef):
        return False
    wgo = go_from_component(ctx, widget)
    if wgo and not go_is_active(ctx, wgo):
        return False
    btn = _craft_widget_button(widget)
    if btn is None:
        return False
    if not bool(btn.try_get("_interactable", False)):
        return False
    bgo = go_from_component(ctx, btn)
    if bgo and not go_is_active(ctx, bgo):
        return False
    for bad_icon in ("m_IconDisabled", "m_IconLocked"):
        ic = widget.try_get(bad_icon)
        if isinstance(ic, OwnedRef):
            igo = go_from_component(ctx, ic)
            if igo and go_is_active(ctx, igo):
                return False
    return True


def _button_interactable(ctx: OwnedContext, btn: Any) -> bool:
    if not isinstance(btn, OwnedRef):
        return False
    if not bool(btn.try_get("_interactable", False)):
        return False
    go = go_from_component(ctx, btn)
    if go and not go_is_active(ctx, go):
        return False
    return True


# ----------------------------------------------------------------------
# DeckManager
# ----------------------------------------------------------------------


class DeckManager:
    """Account deck/collection/banlist inspector & live Deck Editor controller."""

    def __init__(
        self,
        reader: MasterDuelReader,
        actuator: MasterDuelActuator,
        db: Optional[CardDB] = None,
    ) -> None:
        self.reader = reader
        self.actuator = actuator
        self.db = db if db is not None else reader.db

        # Per-PID static/semi-static memory caches
        self._cache_pid: Optional[int] = None
        self._cache_lang: str = ""
        self._game_names: Dict[int, str] = {}
        self._game_name_lower_to_cids: Dict[str, List[int]] = {}
        self._card_rare_map: Dict[int, int] = {}
        self._reg_cache: Dict[int, RegulationRules] = {}
        self._craft_gen_rate: Dict[int, int] = {}
        self._craft_exch_rate: Dict[int, Dict[int, int]] = {}

        # Multi-CID password index (handles alt-art cards that share a YGOPro password)
        self._pwd_to_cids: Dict[int, List[int]] = {}
        for cid, entry in self.db._cid_map.items():
            pwd = entry.get("p")
            if isinstance(pwd, int) and pwd > 0:
                self._pwd_to_cids.setdefault(pwd, []).append(cid)

    # ------------------------------------------------------------------
    # Internal connection & cache management
    # ------------------------------------------------------------------

    def _invalidate_caches(self) -> None:
        self._cache_pid = None
        self._cache_lang = ""
        self._game_names.clear()
        self._game_name_lower_to_cids.clear()
        self._card_rare_map.clear()
        self._reg_cache.clear()
        self._craft_gen_rate.clear()
        self._craft_exch_rate.clear()

    def _connect_ctx(self, pid: Optional[int] = None) -> Tuple[Optional[OwnedContext], str]:
        ok, err = self.reader.ensure_connected(pid)
        if not ok or self.reader._ctx is None:
            return None, err or tr("act.not_connected")
        if self._cache_pid != self.reader._pid:
            self._invalidate_caches()
            self._cache_pid = self.reader._pid
        ctx = self.reader._ctx
        ctx.begin_snapshot()
        return ctx, ""

    def _get_s_data(self, ctx: OwnedContext) -> Dict[str, Any]:
        cw = ctx.get_class("YgomSystem.Utility.ClientWork")
        sd = cw.try_get("s_data")
        return sd.as_dict(200) if isinstance(sd, OwnedRef) else {}

    def _read_game_lang(self, s_data: Dict[str, Any]) -> str:
        pers = s_data.get("Persistence")
        if isinstance(pers, OwnedRef):
            pd = pers.as_dict(30)
            sysd = pd.get("System")
            if isinstance(sysd, OwnedRef):
                lang = sysd.as_dict(50).get("lang")
                if isinstance(lang, str):
                    return lang
        return self._cache_lang or ""

    def _read_items_cp_gems(self, s_data: Dict[str, Any]) -> Tuple[int, int, Dict[str, int]]:
        gems_free = 0
        gems_paid = 0
        cp = {"N": 0, "R": 0, "SR": 0, "UR": 0}
        item = s_data.get("Item")
        if isinstance(item, OwnedRef):
            have = item.as_dict(30).get("have")
            if isinstance(have, OwnedRef):
                hd = have.as_dict(200)
                gems_free = int(hd.get("1", 0) or 0)
                gems_paid = int(hd.get("2", 0) or 0)
                cp["N"] = int(hd.get("3", 0) or 0)
                cp["R"] = int(hd.get("4", 0) or 0)
                cp["SR"] = int(hd.get("5", 0) or 0)
                cp["UR"] = int(hd.get("6", 0) or 0)
        return gems_free, gems_paid, cp

    def _ensure_game_names(self, ctx: OwnedContext, game_lang: str = "") -> Dict[int, str]:
        """Load and cache cid -> active-language card name from YgomGame.Card.Content.s_instance."""
        if self._game_names and (not game_lang or game_lang == self._cache_lang):
            return self._game_names

        self._game_names.clear()
        self._game_name_lower_to_cids.clear()
        try:
            cc = ctx.get_class("YgomGame.Card.Content").try_get("s_instance")
            if not isinstance(cc, OwnedRef):
                return self._game_names
            cids_ref = cc.try_get("cardIntIds")
            streams_ref = cc.try_get("cardStreams")
            if not isinstance(cids_ref, OwnedRef) or not isinstance(streams_ref, OwnedRef):
                return self._game_names

            cids_len = ctx.i32(cids_ref.a + 0x18)
            if cids_len <= 0 or cids_len > 2_000_000:
                return self._game_names
            cids_raw = ctx.memory.read(cids_ref.a + 0x20, cids_len)

            streams = streams_ref.as_array(11)
            if len(streams) < 2:
                return self._game_names
            s0, s1 = streams[0], streams[1]
            if not isinstance(s0, OwnedRef) or not isinstance(s1, OwnedRef):
                return self._game_names
            buf0, len0 = s0.try_get("_buffer"), s0.try_get("_length")
            buf1, len1 = s1.try_get("_buffer"), s1.try_get("_length")
            if (
                not isinstance(buf0, OwnedRef)
                or not isinstance(buf1, OwnedRef)
                or not isinstance(len0, int)
                or not isinstance(len1, int)
                or len0 <= 0
                or len1 <= 0
            ):
                return self._game_names

            idx_raw = ctx.memory.read(buf0.a + 0x20, len0)
            name_raw = ctx.memory.read(buf1.a + 0x20, len1)

            max_slots = len(cids_raw) // 2
            idx_slots = len(idx_raw) // 8
            name_len = len(name_raw)

            names: Dict[int, str] = {}
            rev: Dict[str, List[int]] = {}
            for slot in range(max_slots):
                card_idx = struct.unpack_from("<H", cids_raw, slot * 2)[0]
                if card_idx == 0 or card_idx + 1 >= idx_slots:
                    continue
                off0 = struct.unpack_from("<I", idx_raw, card_idx * 8)[0]
                off1 = struct.unpack_from("<I", idx_raw, (card_idx + 1) * 8)[0]
                if off0 >= off1 or off1 > name_len:
                    continue
                raw_slice = name_raw[off0:off1].split(b"\x00", 1)[0]
                if not raw_slice:
                    continue
                nm = raw_slice.decode("utf-8", errors="replace").strip()
                if not nm:
                    continue
                cid = 3001 + slot
                names[cid] = nm
                rev.setdefault(nm.lower(), []).append(cid)

            self._game_names = names
            self._game_name_lower_to_cids = rev
            if game_lang:
                self._cache_lang = game_lang
        except Exception:
            pass
        return self._game_names

    def _ensure_card_rare_map(
        self, ctx: OwnedContext, s_data: Dict[str, Any]
    ) -> Dict[int, int]:
        if self._card_rare_map:
            return self._card_rare_map
        master = s_data.get("Master")
        if isinstance(master, OwnedRef):
            cr = master.as_dict(60).get("CardRare")
            if isinstance(cr, OwnedRef):
                self._card_rare_map = _read_str_int_dict_fast(ctx, cr, fallback_limit=25000)
        return self._card_rare_map

    def _ensure_craft_rates(self, s_data: Dict[str, Any]) -> None:
        if self._craft_gen_rate and self._craft_exch_rate:
            return
        craft = s_data.get("Craft")
        if not isinstance(craft, OwnedRef):
            return
        cd = craft.as_dict(30)
        gen = cd.get("generate_rate_list")
        if isinstance(gen, OwnedRef):
            for rk, rv in gen.as_dict(10).items():
                if isinstance(rk, str) and rk.isdigit() and isinstance(rv, OwnedRef):
                    inner = rv.as_dict(10)
                    # Normal finish rate key "1" -> 30
                    cost = inner.get("1")
                    if isinstance(cost, int):
                        self._craft_gen_rate[int(rk)] = cost
        exch = cd.get("exchange_rate_list")
        if isinstance(exch, OwnedRef):
            for rk, rv in exch.as_dict(10).items():
                if isinstance(rk, str) and rk.isdigit() and isinstance(rv, OwnedRef):
                    inner = rv.as_dict(10)
                    self._craft_exch_rate[int(rk)] = {
                        int(pk): int(pv)
                        for pk, pv in inner.items()
                        if isinstance(pk, str) and pk.isdigit() and isinstance(pv, int)
                    }

    def _craft_cost_for_rarity(self, rarity_id: int) -> int:
        return self._craft_gen_rate.get(rarity_id, DEFAULT_CRAFT_COST)

    def _dismantle_return_for(self, rarity_id: int, finish_id: int = 1) -> int:
        by_fin = self._craft_exch_rate.get(rarity_id)
        if by_fin and finish_id in by_fin:
            return by_fin[finish_id]
        return DEFAULT_DISMANTLE_RETURN.get(finish_id, 10)

    def _read_owned_details(
        self, ctx: OwnedContext, s_data: Dict[str, Any]
    ) -> Dict[int, Dict[str, int]]:
        cards = s_data.get("Cards")
        if not isinstance(cards, OwnedRef):
            return {}
        have = cards.as_dict(20).get("have")
        if not isinstance(have, OwnedRef):
            return {}
        return _read_cards_have_fast(ctx, have)

    def _read_regulation_from_s_data(
        self, s_data: Dict[str, Any], reg_id: int = DEFAULT_REGULATION_ID
    ) -> RegulationRules:
        if reg_id in self._reg_cache:
            return self._reg_cache[reg_id]

        rule_name = ""
        reg_top = s_data.get("Regulation")
        if isinstance(reg_top, OwnedRef):
            rl = reg_top.as_dict(20).get("rule_list")
            if isinstance(rl, OwnedRef):
                rule_name = str(rl.as_dict(50).get(str(reg_id), "") or "")

        forbidden: Set[int] = set()
        limited: Set[int] = set()
        semi_limited: Set[int] = set()
        unlimited: Set[int] = set()

        master = s_data.get("Master")
        if isinstance(master, OwnedRef):
            mreg = master.as_dict(60).get("Regulation")
            if isinstance(mreg, OwnedRef):
                reg_obj = mreg.as_dict(50).get(str(reg_id))
                if isinstance(reg_obj, OwnedRef):
                    avail = reg_obj.as_dict(20).get("available")
                    if isinstance(avail, OwnedRef):
                        avd = avail.as_dict(20)
                        for key, target in (
                            ("a0", forbidden),
                            ("a1", limited),
                            ("a2", semi_limited),
                            ("a3", unlimited),
                        ):
                            lst = avd.get(key)
                            if isinstance(lst, OwnedRef):
                                for item in lst.as_list(2000):
                                    if isinstance(item, int):
                                        target.add(item)

        rules = RegulationRules(
            reg_id=reg_id,
            rule_name=rule_name,
            forbidden=forbidden,
            limited=limited,
            semi_limited=semi_limited,
            unlimited=unlimited,
        )
        if forbidden or limited or semi_limited or rule_name:
            self._reg_cache[reg_id] = rules
        return rules

    def _read_deck_list_cache(
        self, s_data: Dict[str, Any]
    ) -> Dict[int, Tuple[List[int], List[int]]]:
        """Parse s_data['DeckList'] -> {deck_id: (main_cids, extra_cids)}."""
        out: Dict[int, Tuple[List[int], List[int]]] = {}
        dl = s_data.get("DeckList")
        if not isinstance(dl, OwnedRef):
            return out
        for dk, dv in dl.as_dict(100).items():
            if not (isinstance(dk, str) and dk.isdigit() and isinstance(dv, OwnedRef)):
                continue
            vd = dv.as_dict(20)
            m_ids: List[int] = []
            e_ids: List[int] = []
            m_obj = vd.get("m")
            if isinstance(m_obj, OwnedRef):
                ids_ref = m_obj.as_dict(10).get("ids")
                if isinstance(ids_ref, OwnedRef):
                    m_ids = [int(x) for x in ids_ref.as_list(100) if isinstance(x, int)]
            e_obj = vd.get("e")
            if isinstance(e_obj, OwnedRef):
                ids_ref = e_obj.as_dict(10).get("ids")
                if isinstance(ids_ref, OwnedRef):
                    e_ids = [int(x) for x in ids_ref.as_list(50) if isinstance(x, int)]
            out[int(dk)] = (m_ids, e_ids)
        return out

    def _find_deck_editor_vc(self, ctx: OwnedContext) -> Optional[OwnedRef]:
        try:
            cvcm = ctx.get_class("YgomGame.Menu.ContentViewControllerManager").try_get("Instance")
            if not isinstance(cvcm, OwnedRef):
                return None
            vs = cvcm.try_get("viewStack")
            if not isinstance(vs, OwnedRef):
                return None
            for vc in reversed(vs.as_list(25)):
                if isinstance(vc, OwnedRef) and "DeckEditViewController2" in vc.class_name():
                    return vc
        except Exception:
            return None
        return None

    def _read_live_deck_cids(self, vc: OwnedRef) -> Tuple[List[int], List[int]]:
        """Read (main_cids, extra_cids) from live DeckEditViewController2.m_DeckView."""
        dv = vc.try_get("m_DeckView")
        if not isinstance(dv, OwnedRef):
            return [], []
        main_cids: List[int] = []
        extra_cids: List[int] = []
        m_list = dv.try_get("mainCardDataList")
        if isinstance(m_list, OwnedRef):
            for cd in m_list.as_list(100):
                if isinstance(cd, OwnedRef):
                    cid = cd.try_get("CardID")
                    if isinstance(cid, int) and cid > 0:
                        main_cids.append(cid)
        e_list = dv.try_get("extraCardDataList")
        if isinstance(e_list, OwnedRef):
            for cd in e_list.as_list(50):
                if isinstance(cd, OwnedRef):
                    cid = cd.try_get("CardID")
                    if isinstance(cid, int) and cid > 0:
                        extra_cids.append(cid)
        return main_cids, extra_cids

    def _build_deck_entries(
        self,
        cids: List[int],
        section: str,
        rules: RegulationRules,
        owned_details: Dict[int, Dict[str, int]],
        rare_map: Dict[int, int],
        game_names: Dict[int, str],
    ) -> List[DeckCardEntry]:
        counts = Counter(cids)
        entries: List[DeckCardEntry] = []
        for cid, cnt in counts.items():
            info = self.db.get_by_cid(cid)
            cn_name = info.name if info else (game_names.get(cid) or tr("card.number", cid=cid))
            gname = game_names.get(cid, "")
            h = owned_details.get(cid)
            owned = int(h.get("tn", 0)) if h else 0
            rar_id = int(h.get("r", 0)) if (h and h.get("r")) else rare_map.get(cid, 0)
            limit = rules.limit_for(cid)
            entries.append(
                DeckCardEntry(
                    cid=cid,
                    count=cnt,
                    cn_name=cn_name,
                    game_name=gname,
                    rarity=_rarity_label(rar_id),
                    rarity_id=rar_id,
                    owned=owned,
                    limit=limit,
                    banlist_tag=_banlist_tag(limit),
                    category=_card_category(info, section=section),
                    section=section,
                    type_short=short_card_type(info) if info else "",
                )
            )

        cat_order = {"monster": 0, "spell": 1, "trap": 2, "extra": 3}
        entries.sort(
            key=lambda e: (
                cat_order.get(e.category, 9),
                -e.rarity_id,
                -e.count,
                e.cid,
            )
        )
        return entries

    # ------------------------------------------------------------------
    # Public Read-Only APIs
    # ------------------------------------------------------------------

    def get_regulation(self, reg_id: int = DEFAULT_REGULATION_ID) -> RegulationRules:
        """Read banlist / limit rules for a given regulation_id (default 1065 = Standard)."""
        ctx, _err = self._connect_ctx()
        if ctx is None:
            return self._reg_cache.get(reg_id, RegulationRules(reg_id=reg_id))
        s_data = self._get_s_data(ctx)
        return self._read_regulation_from_s_data(s_data, reg_id=reg_id)

    def resolve_card(
        self, query: str
    ) -> Optional[Tuple[int, str, str]]:
        """Resolve cid / 8-digit password / Chinese name / active-language name -> (cid, cn_name, game_name)."""
        q = (query or "").strip()
        if not q:
            return None

        # Best-effort load active-language names & CardRare from running game (works offline too via CardDB)
        ctx, _err = self._connect_ctx()
        game_names: Dict[int, str] = {}
        rare_map: Dict[int, int] = {}
        if ctx is not None:
            s_data = self._get_s_data(ctx)
            lang = self._read_game_lang(s_data)
            game_names = self._ensure_game_names(ctx, lang)
            rare_map = self._ensure_card_rare_map(ctx, s_data)

        def _make_tuple(cid: int) -> Tuple[int, str, str]:
            info = self.db.get_by_cid(cid)
            cn = info.name if info else (game_names.get(cid) or tr("card.number", cid=cid))
            gn = game_names.get(cid, "")
            return (cid, cn, gn)

        def _pick_best_cid(candidates: Iterable[int]) -> Optional[int]:
            uniq = list(dict.fromkeys(c for c in candidates if c > 0))
            if not uniq:
                return None
            # Prefer real playable cards present in Master.CardRare
            in_rare = [c for c in uniq if c in rare_map]
            pool = in_rare if in_rare else uniq
            # Prefer canonical Konami CIDs (>= 4007) over alt-art reprints in 3001..4006
            canonical = [c for c in pool if c >= 4007]
            if canonical:
                return min(canonical)
            return min(pool)

        # 1. Numeric query: 8-digit password or Master Duel CID
        if q.isdigit():
            num = int(q)
            if num >= 100000:
                # 8-digit YGOPro password first (prefer canonical CID when alt-arts share password)
                pwd_cids = self._pwd_to_cids.get(num)
                if pwd_cids:
                    best = _pick_best_cid(pwd_cids)
                    if best:
                        return _make_tuple(best)
                info = self.db.get_by_password(num)
                if info and info.cid > 0:
                    return _make_tuple(info.cid)
                # Try cid_map fallback if someone passed a very large CID
                if num in game_names or num in rare_map or self.db.get_by_cid(num):
                    return _make_tuple(num)
                return None
            # Smaller integer -> Master Duel CID first
            if num in game_names or num in rare_map or self.db.get_by_cid(num):
                return _make_tuple(num)
            pwd_cids = self._pwd_to_cids.get(num)
            if pwd_cids:
                best = _pick_best_cid(pwd_cids)
                if best:
                    return _make_tuple(best)
            info = self.db.get_by_password(num)
            if info and info.cid > 0:
                return _make_tuple(info.cid)
            return None

        q_low = q.lower()

        # 2. Exact match in active-language game names
        exact_game = self._game_name_lower_to_cids.get(q_low)
        if exact_game:
            best = _pick_best_cid(exact_game)
            if best:
                return _make_tuple(best)

        # 3. Exact match in CardDB SQLite Chinese names
        rows = self.db.find_names(q, limit=10, exact=True)
        if rows:
            cids: List[int] = []
            for code, _name in rows:
                mapped = self._pwd_to_cids.get(code)
                if mapped:
                    cids.extend(mapped)
                else:
                    c = self.db._pwd_to_cid.get(code, 0)
                    if c > 0:
                        cids.append(c)
            best = _pick_best_cid(cids)
            if best:
                return _make_tuple(best)

        # 4. Exact match in CardDB._cid_map fallback names
        exact_cm = [
            cid
            for cid, entry in self.db._cid_map.items()
            if (entry.get("n") or "").strip().lower() == q_low
        ]
        if exact_cm:
            best = _pick_best_cid(exact_cm)
            if best:
                return _make_tuple(best)

        # 5. Substring match in CardDB SQLite names (prefix first, then shortest name)
        # Tuple: (tier, not_in_rare, is_alt_art_low_cid, name_len, cid)
        scored: List[Tuple[int, int, int, int, int]] = []
        rows = self.db.find_names(q, limit=60)
        if rows:
            for code, nm in rows:
                mapped = self._pwd_to_cids.get(code) or (
                    [self.db._pwd_to_cid[code]] if code in self.db._pwd_to_cid else []
                )
                nm_s = (nm or "").strip()
                tier = 0 if nm_s.lower().startswith(q_low) else 1
                for cid in mapped:
                    if cid <= 0:
                        continue
                    not_rare = 0 if (not rare_map or cid in rare_map) else 1
                    is_low = 0 if cid >= 4007 else 1
                    scored.append((tier, not_rare, is_low, len(nm_s), cid))

        # 6. Substring match in active-language game names
        if game_names:
            for cid, gn in game_names.items():
                gn_low = gn.lower()
                if q_low in gn_low:
                    tier = 0 if gn_low.startswith(q_low) else 1
                    not_rare = 0 if (not rare_map or cid in rare_map) else 1
                    is_low = 0 if cid >= 4007 else 1
                    scored.append((tier, not_rare, is_low, len(gn), cid))

        # 7. Substring match in CardDB._cid_map names if still empty
        if not scored:
            for cid, entry in self.db._cid_map.items():
                nm_s = (entry.get("n") or "").strip()
                if q_low in nm_s.lower():
                    tier = 0 if nm_s.lower().startswith(q_low) else 1
                    not_rare = 0 if (not rare_map or cid in rare_map) else 1
                    is_low = 0 if cid >= 4007 else 1
                    scored.append((tier, not_rare, is_low, len(nm_s), cid))

        if scored:
            scored.sort()
            return _make_tuple(scored[0][4])
        return None

    def audit_deck(
        self,
        main_cids: List[int],
        extra_cids: List[int],
        reg_id: int = DEFAULT_REGULATION_ID,
        owned_map: Optional[Dict[int, int]] = None,
    ) -> DeckAudit:
        """Audit a deck against regulation banlist, deck size rules, and card ownership."""
        ctx, _err = self._connect_ctx()
        s_data: Dict[str, Any] = {}
        rare_map: Dict[int, int] = dict(self._card_rare_map)
        game_names: Dict[int, str] = dict(self._game_names)
        if ctx is not None:
            s_data = self._get_s_data(ctx)
            lang = self._read_game_lang(s_data)
            game_names = self._ensure_game_names(ctx, lang)
            rare_map = self._ensure_card_rare_map(ctx, s_data)
            self._ensure_craft_rates(s_data)
            rules = self._read_regulation_from_s_data(s_data, reg_id=reg_id)
            if owned_map is None:
                owned_details = self._read_owned_details(ctx, s_data)
                owned_map = {cid: int(d.get("tn", 0)) for cid, d in owned_details.items()}
        else:
            rules = self._reg_cache.get(reg_id, RegulationRules(reg_id=reg_id))

        main_count = len(main_cids)
        extra_count = len(extra_cids)
        issues: List[str] = []
        illegal_cids: Dict[int, int] = {}
        banlist_excess_cids: Dict[int, int] = {}
        missing_cids: Dict[int, int] = {}
        craft_cost: Dict[str, int] = {"N": 0, "R": 0, "SR": 0, "UR": 0}
        is_legal = True

        if main_count < 40:
            is_legal = False
            issues.append(tr("deck.main_too_few", main_count=main_count))
        elif main_count > 60:
            is_legal = False
            issues.append(tr("deck.main_too_many", main_count=main_count))

        if extra_count > 15:
            is_legal = False
            issues.append(tr("deck.extra_too_many", extra_count=extra_count))

        all_counts = Counter(main_cids + extra_cids)
        for cid, cnt in sorted(all_counts.items()):
            info = self.db.get_by_cid(cid)
            cname = info.name if info else (game_names.get(cid) or tr("card.number", cid=cid))
            limit = rules.limit_for(cid)
            rar_id = rare_map.get(cid, 0)
            rar_str = _rarity_label(rar_id) or "UR"

            ban_excess = max(0, cnt - limit)
            if ban_excess > 0:
                is_legal = False
                banlist_excess_cids[cid] = ban_excess
                if limit == 0:
                    issues.append(
                        tr("deck.issue_forbidden", cname=cname, cid=cid, cnt=cnt)
                    )
                else:
                    issues.append(
                        tr(
                            "deck.issue_limit",
                            cname=cname,
                            cid=cid,
                            banlist_tag=_banlist_tag(limit),
                            cnt=cnt,
                            limit=limit,
                            ban_excess=ban_excess,
                        )
                    )

            own_excess = 0
            if owned_map is not None:
                owned = int(owned_map.get(cid, 0))
                if cnt > owned:
                    is_legal = False
                    own_excess = cnt - owned
                    legal_needed = min(cnt, limit)
                    missing = max(0, legal_needed - owned)
                    if missing > 0:
                        missing_cids[cid] = missing
                        cost = self._craft_cost_for_rarity(rar_id) * missing
                        if rar_str in craft_cost:
                            craft_cost[rar_str] += cost
                        issues.append(
                            tr(
                                "deck.issue_short",
                                cname=cname,
                                cid=cid,
                                cnt=cnt,
                                owned=owned,
                                missing=missing,
                                cost=cost,
                                rar_str=rar_str,
                            )
                        )
                    elif ban_excess == 0:
                        issues.append(
                            tr("deck.issue_unowned", cname=cname, cid=cid, cnt=cnt, owned=owned, own_excess=own_excess)
                        )

            remove_needed = max(ban_excess, own_excess)
            if remove_needed > 0:
                illegal_cids[cid] = remove_needed

        return DeckAudit(
            reg_id=reg_id,
            main_count=main_count,
            extra_count=extra_count,
            is_legal=is_legal,
            issues=issues,
            illegal_cids=illegal_cids,
            banlist_excess_cids=banlist_excess_cids,
            missing_cids=missing_cids,
            craft_cost=craft_cost,
        )

    def get_account_summary(self, pid: Optional[int] = None) -> AccountDeckSummary:
        """Read account-wide gems, CP, owned unique cards, and deck list from ClientWork.s_data."""
        ctx, err = self._connect_ctx(pid)
        if ctx is None:
            return AccountDeckSummary(connected=False, error=err)

        try:
            s_data = self._get_s_data(ctx)
            game_lang = self._read_game_lang(s_data)
            gems_free, gems_paid, cp = self._read_items_cp_gems(s_data)
            self._ensure_game_names(ctx, game_lang)
            self._ensure_card_rare_map(ctx, s_data)
            self._ensure_craft_rates(s_data)

            # Owned unique card count
            owned_details = self._read_owned_details(ctx, s_data)
            owned_map = {cid: int(d.get("tn", 0)) for cid, d in owned_details.items()}
            owned_unique = sum(1 for n in owned_map.values() if n > 0)

            # Regulation rule list
            regulations: Dict[int, str] = {}
            reg_top = s_data.get("Regulation")
            if isinstance(reg_top, OwnedRef):
                rl = reg_top.as_dict(20).get("rule_list")
                if isinstance(rl, OwnedRef):
                    for rk, rv in rl.as_dict(50).items():
                        if isinstance(rk, str) and rk.isdigit():
                            regulations[int(rk)] = str(rv or "")

            # Cached DeckList contents (if any decks have been opened)
            cached_lists = self._read_deck_list_cache(s_data)

            # Decks metadata
            main_deck_id = 0
            deck_count = 0
            deck_max = 0
            decks: List[DeckMeta] = []
            deck_root = s_data.get("Deck")
            if isinstance(deck_root, OwnedRef):
                dd = deck_root.as_dict(50)
                main_deck_id = int(dd.get("maindeck_id", 0) or 0)
                deck_count = int(dd.get("num", 0) or 0)
                deck_max = int(dd.get("deckMax", 0) or 0)
                dlist = dd.get("list")
                if isinstance(dlist, OwnedRef):
                    for dk, dv in dlist.as_dict(100).items():
                        if not isinstance(dv, OwnedRef):
                            continue
                        meta_d = dv.as_dict(30)
                        did = int(meta_d.get("deck_id", 0) or (int(dk) if str(dk).isdigit() else 0))
                        reg_id = int(meta_d.get("regulation_id", DEFAULT_REGULATION_ID) or DEFAULT_REGULATION_ID)
                        c_main: Optional[int] = None
                        c_extra: Optional[int] = None
                        ill_cnt: Optional[int] = None
                        if did in cached_lists:
                            m_ids, e_ids = cached_lists[did]
                            c_main = len(m_ids)
                            c_extra = len(e_ids)
                            audit = self.audit_deck(
                                m_ids, e_ids, reg_id=reg_id, owned_map=owned_map
                            )
                            ill_cnt = sum(audit.illegal_cids.values())
                        decks.append(
                            DeckMeta(
                                deck_id=did,
                                name=str(meta_d.get("name", "") or ""),
                                regulation_id=reg_id,
                                is_main=(did == main_deck_id and main_deck_id != 0),
                                status=int(meta_d.get("status", 0) or 0),
                                created_ts=int(meta_d.get("ct", 0) or 0),
                                edited_ts=int(meta_d.get("et", 0) or 0),
                                cached_main_count=c_main,
                                cached_extra_count=c_extra,
                                illegal_count=ill_cnt,
                            )
                        )

            decks.sort(key=lambda d: (0 if d.is_main else 1, -d.edited_ts, d.deck_id))
            if not deck_count and decks:
                deck_count = len(decks)

            return AccountDeckSummary(
                connected=True,
                pid=self.reader._pid,
                game_lang=game_lang,
                gems_free=gems_free,
                gems_paid=gems_paid,
                cp=cp,
                owned_unique_cards=owned_unique,
                main_deck_id=main_deck_id,
                deck_count=deck_count,
                deck_max=deck_max,
                decks=decks,
                regulations=regulations,
            )
        except Exception as exc:
            return AccountDeckSummary(connected=False, pid=self.reader._pid, error=tr("deck.account_failed", exc=exc))

    def get_deck_detail(
        self, deck_query: Optional[str] = None, pid: Optional[int] = None
    ) -> DeckDetailResult:
        """Read full grouped Main/Extra card list & legality audit for a deck."""
        ctx, err = self._connect_ctx(pid)
        if ctx is None:
            return DeckDetailResult(ok=False, error=err)

        try:
            s_data = self._get_s_data(ctx)
            game_lang = self._read_game_lang(s_data)
            game_names = self._ensure_game_names(ctx, game_lang)
            rare_map = self._ensure_card_rare_map(ctx, s_data)
            self._ensure_craft_rates(s_data)
            owned_details = self._read_owned_details(ctx, s_data)
            owned_map = {cid: int(d.get("tn", 0)) for cid, d in owned_details.items()}

            q = (deck_query or "").strip()

            # 1. Check live DeckEditViewController2 first
            vc = self._find_deck_editor_vc(ctx)
            if vc is not None:
                live_id = int(vc.try_get("m_DeckID", 0) or 0)
                live_name = str(vc.try_get("m_DeckName", "") or "")
                live_reg = int(vc.try_get("m_RegulationID", DEFAULT_REGULATION_ID) or DEFAULT_REGULATION_ID)
                matches_live = (
                    not q
                    or (q.isdigit() and int(q) == live_id)
                    or (q.lower() in live_name.lower())
                )
                if matches_live:
                    main_cids, extra_cids = self._read_live_deck_cids(vc)
                    rules = self._read_regulation_from_s_data(s_data, reg_id=live_reg)
                    main_entries = self._build_deck_entries(
                        main_cids, "main", rules, owned_details, rare_map, game_names
                    )
                    extra_entries = self._build_deck_entries(
                        extra_cids, "extra", rules, owned_details, rare_map, game_names
                    )
                    audit = self.audit_deck(
                        main_cids, extra_cids, reg_id=live_reg, owned_map=owned_map
                    )
                    return DeckDetailResult(
                        ok=True,
                        deck_id=live_id,
                        name=live_name,
                        regulation_id=live_reg,
                        source="live_editor",
                        game_lang=game_lang,
                        cards_loaded=True,
                        main_cards=main_entries,
                        extra_cards=extra_entries,
                        audit=audit,
                        message=tr("deck.from_editor"),
                    )

            # 2. Look up in ClientWork.s_data['Deck']['list'] & 'DeckList'
            deck_root = s_data.get("Deck")
            dd = deck_root.as_dict(50) if isinstance(deck_root, OwnedRef) else {}
            main_deck_id = int(dd.get("maindeck_id", 0) or 0)
            dlist_ref = dd.get("list")
            metas: List[Tuple[int, str, int]] = []
            if isinstance(dlist_ref, OwnedRef):
                for dk, dv in dlist_ref.as_dict(100).items():
                    if not isinstance(dv, OwnedRef):
                        continue
                    md = dv.as_dict(30)
                    did = int(md.get("deck_id", 0) or (int(dk) if str(dk).isdigit() else 0))
                    nm = str(md.get("name", "") or "")
                    rg = int(md.get("regulation_id", DEFAULT_REGULATION_ID) or DEFAULT_REGULATION_ID)
                    metas.append((did, nm, rg))

            target_meta: Optional[Tuple[int, str, int]] = None
            if not q:
                target_meta = next((m for m in metas if m[0] == main_deck_id), None)
                if target_meta is None and metas:
                    target_meta = metas[0]
            else:
                if q.isdigit():
                    qid = int(q)
                    target_meta = next((m for m in metas if m[0] == qid), None)
                if target_meta is None:
                    q_low = q.lower()
                    target_meta = next((m for m in metas if m[1].lower() == q_low), None)
                if target_meta is None:
                    q_low = q.lower()
                    target_meta = next((m for m in metas if q_low in m[1].lower()), None)

            if target_meta is None:
                avail = ", ".join(f"{m[1]}({m[0]})" for m in metas[:12])
                return DeckDetailResult(
                    ok=False,
                    error=tr("deck.not_found", deck_query=deck_query, avail=avail),
                )

            did, dname, dreg = target_meta
            cached_lists = self._read_deck_list_cache(s_data)
            if did not in cached_lists:
                return DeckDetailResult(
                    ok=True,
                    deck_id=did,
                    name=dname,
                    regulation_id=dreg,
                    source="meta_only",
                    game_lang=game_lang,
                    cards_loaded=False,
                    message=(
                        tr("deck.not_cached", dname=dname, did=did)
                    ),
                )

            main_cids, extra_cids = cached_lists[did]
            rules = self._read_regulation_from_s_data(s_data, reg_id=dreg)
            main_entries = self._build_deck_entries(
                main_cids, "main", rules, owned_details, rare_map, game_names
            )
            extra_entries = self._build_deck_entries(
                extra_cids, "extra", rules, owned_details, rare_map, game_names
            )
            audit = self.audit_deck(
                main_cids, extra_cids, reg_id=dreg, owned_map=owned_map
            )
            return DeckDetailResult(
                ok=True,
                deck_id=did,
                name=dname,
                regulation_id=dreg,
                source="client_work",
                game_lang=game_lang,
                cards_loaded=True,
                main_cards=main_entries,
                extra_cards=extra_entries,
                audit=audit,
                message=tr("deck.from_cache"),
            )
        except Exception as exc:
            return DeckDetailResult(ok=False, error=tr("deck.detail_failed", exc=exc))

    def search_inventory(
        self,
        query: str = "",
        rarity: Optional[str] = None,
        owned_only: bool = True,
        dismantleable_only: bool = False,
        limit: int = 30,
        reg_id: int = DEFAULT_REGULATION_ID,
        pid: Optional[int] = None,
    ) -> InventorySearchResult:
        """Search owned collection (or full card pool when owned_only=False) across CN/active-lang/cid/password."""
        ctx, err = self._connect_ctx(pid)
        if ctx is None:
            return InventorySearchResult(ok=False, query=query, error=err)

        try:
            s_data = self._get_s_data(ctx)
            game_lang = self._read_game_lang(s_data)
            _gf, _gp, cp = self._read_items_cp_gems(s_data)
            game_names = self._ensure_game_names(ctx, game_lang)
            rare_map = self._ensure_card_rare_map(ctx, s_data)
            self._ensure_craft_rates(s_data)
            rules = self._read_regulation_from_s_data(s_data, reg_id=reg_id)
            owned_details = self._read_owned_details(ctx, s_data)

            q = (query or "").strip()
            q_low = q.lower()
            want_rar_id: Optional[int] = None
            if rarity:
                r_up = rarity.strip().upper()
                want_rar_id = RARITY_NAME_TO_ID.get(r_up)

            # Determine candidate CIDs
            candidate_cids: List[int] = []
            if q and q.isdigit():
                num = int(q)
                if num >= 100000:
                    info = self.db.get_by_password(num)
                    if info and info.cid > 0:
                        candidate_cids = [info.cid]
                else:
                    if num in owned_details or num in rare_map or num in game_names or self.db.get_by_cid(num):
                        candidate_cids = [num]
            elif owned_only:
                candidate_cids = list(owned_details.keys())
            else:
                # Full playable card pool (Master.CardRare union owned_details)
                all_pool: Set[int] = set(rare_map.keys()) | set(owned_details.keys())
                if not q:
                    candidate_cids = sorted(all_pool)
                else:
                    matched_set: Set[int] = set()
                    # Match Chinese CardDB SQLite names
                    for code, _name in self.db.find_names(q, limit=500):
                        cid = self.db._pwd_to_cid.get(code, 0)
                        if cid > 0 and (cid in all_pool or not all_pool):
                            matched_set.add(cid)
                    # Match active-language game names
                    for cid, gn in game_names.items():
                        if q_low in gn.lower() and (cid in all_pool or not all_pool):
                            matched_set.add(cid)
                    # Match CardDB._cid_map fallback names
                    for cid, entry in self.db._cid_map.items():
                        if q_low in (entry.get("n") or "").lower() and (cid in all_pool or not all_pool):
                            matched_set.add(cid)
                    candidate_cids = sorted(matched_set)

            # Cards named like this only in a language that is neither shown nor used by the game
            other_name_cids: Set[int] = set()
            if q and not q.isdigit() and not any(q_low in gn.lower() for gn in game_names.values()):
                other_name_cids = {
                    self.db._pwd_to_cid.get(code, 0) for code, _name in self.db.find_names(q, limit=500)
                }

            # Filter & build results
            matched_items: List[Tuple[int, OwnedCardInfo]] = []
            for cid in candidate_cids:
                h = owned_details.get(cid)
                total_owned = int(h.get("tn", 0)) if h else 0
                if owned_only and total_owned <= 0:
                    continue
                normal = int(h.get("n", 0)) if h else 0
                glossy = int(h.get("p1n", 0)) if h else 0
                royal = int(h.get("p2n", 0)) if h else 0
                dismantleable = normal + glossy + royal
                locked = (
                    (int(h.get("p_n", 0)) + int(h.get("p_p1n", 0)) + int(h.get("p_p2n", 0)))
                    if h
                    else 0
                )
                if dismantleable_only and dismantleable <= 0:
                    continue
                rar_id = int(h.get("r", 0)) if (h and h.get("r")) else rare_map.get(cid, 0)
                if want_rar_id is not None and rar_id != want_rar_id:
                    continue

                info = self.db.get_by_cid(cid)
                cn_name = info.name if info else (game_names.get(cid) or tr("card.number", cid=cid))
                gname = game_names.get(cid, "")
                pwd = info.code if (info and info.code > 0) else self.db.cid_to_password(cid)

                match_rank = 2
                if q:
                    if q.isdigit():
                        num = int(q)
                        if cid == num or pwd == num:
                            match_rank = 0
                        else:
                            continue
                    else:
                        cn_low = cn_name.lower()
                        gn_low = gname.lower()
                        if cn_low == q_low or gn_low == q_low:
                            match_rank = 0
                        elif cn_low.startswith(q_low) or gn_low.startswith(q_low):
                            match_rank = 1
                        elif q_low in cn_low or q_low in gn_low or cid in other_name_cids:
                            match_rank = 2
                        else:
                            continue

                lim = rules.limit_for(cid)
                matched_items.append(
                    (
                        match_rank,
                        OwnedCardInfo(
                            cid=cid,
                            cn_name=cn_name,
                            game_name=gname,
                            rarity=_rarity_label(rar_id),
                            rarity_id=rar_id,
                            total_owned=total_owned,
                            dismantleable=dismantleable,
                            normal=normal,
                            glossy=glossy,
                            royal=royal,
                            locked_total=locked,
                            limit=lim,
                            banlist_tag=_banlist_tag(lim),
                            craft_cost=self._craft_cost_for_rarity(rar_id),
                            dismantle_return=self._dismantle_return_for(rar_id, 1),
                            type_short=short_card_type(info) if info else "",
                            password=pwd,
                        ),
                    )
                )

            matched_items.sort(
                key=lambda t: (
                    t[0],
                    0 if t[1].total_owned > 0 else 1,
                    -t[1].rarity_id,
                    -t[1].total_owned,
                    t[1].cid,
                )
            )
            total_matches = len(matched_items)
            cap = max(1, min(limit, 200))
            items = [t[1] for t in matched_items[:cap]]

            return InventorySearchResult(
                ok=True,
                query=query,
                game_lang=game_lang,
                total_matches=total_matches,
                items=items,
                cp=cp,
            )
        except Exception as exc:
            return InventorySearchResult(ok=False, query=query, error=tr("deck.inventory_failed", exc=exc))

    def check_cards(
        self,
        queries: List[str] | str,
        reg_id: int = DEFAULT_REGULATION_ID,
        pid: Optional[int] = None,
    ) -> List[CardCheckItem]:
        """Batch-check a list (or comma/newline-separated string) of card queries for ownership, rarity, limit, and craft cost."""
        if isinstance(queries, str):
            raw_list = re.split(r"[\r\n,，;；]+", queries)
        else:
            raw_list = list(queries)
        cleaned = [x.strip() for x in raw_list if x and x.strip()]
        if not cleaned:
            return []

        ctx, _err = self._connect_ctx(pid)
        owned_details: Dict[int, Dict[str, int]] = {}
        rare_map: Dict[int, int] = dict(self._card_rare_map)
        rules = RegulationRules(reg_id=reg_id)
        if ctx is not None:
            s_data = self._get_s_data(ctx)
            lang = self._read_game_lang(s_data)
            self._ensure_game_names(ctx, lang)
            rare_map = self._ensure_card_rare_map(ctx, s_data)
            self._ensure_craft_rates(s_data)
            rules = self._read_regulation_from_s_data(s_data, reg_id=reg_id)
            owned_details = self._read_owned_details(ctx, s_data)

        results: List[CardCheckItem] = []
        for q in cleaned:
            resolved = self.resolve_card(q)
            if resolved is None:
                results.append(CardCheckItem(query=q, found=False, error=tr("deck.card_no_match", query=q)))
                continue
            cid, cn_name, game_name = resolved
            h = owned_details.get(cid)
            owned = int(h.get("tn", 0)) if h else 0
            dismantleable = (
                (int(h.get("n", 0)) + int(h.get("p1n", 0)) + int(h.get("p2n", 0)))
                if h
                else 0
            )
            rar_id = int(h.get("r", 0)) if (h and h.get("r")) else rare_map.get(cid, 0)
            lim = rules.limit_for(cid)
            results.append(
                CardCheckItem(
                    query=q,
                    found=True,
                    cid=cid,
                    cn_name=cn_name,
                    game_name=game_name,
                    rarity=_rarity_label(rar_id),
                    rarity_id=rar_id,
                    owned=owned,
                    dismantleable=dismantleable,
                    limit=lim,
                    banlist_tag=_banlist_tag(lim),
                    craft_cost=self._craft_cost_for_rarity(rar_id),
                )
            )
        return results

    # ------------------------------------------------------------------
    # Live Deck Editor State Reader
    # ------------------------------------------------------------------

    def _read_visible_collection(
        self,
        ctx: OwnedContext,
        vc: OwnedRef,
        rules: RegulationRules,
        owned_details: Dict[int, Dict[str, int]],
        rare_map: Dict[int, int],
        game_names: Dict[int, str],
    ) -> List[VisibleCollectionCard]:
        cv = vc.try_get("m_CollectionView")
        if not isinstance(cv, OwnedRef):
            return []
        cla = cv.try_get("m_CardListArea")
        if not isinstance(cla, OwnedRef):
            return []
        epc = cla.try_get("entityPoolController")
        if not isinstance(epc, OwnedRef):
            return []
        ael = epc.try_get("m_ActiveEntityList")
        if not isinstance(ael, OwnedRef):
            return []

        raw_strips: List[Tuple[float, float, int, int, int, OwnedRef]] = []
        for go_ref in ael.as_list(200):
            if not isinstance(go_ref, OwnedRef) or not go_ref.a:
                continue
            try:
                ngo = ctx.ptr(go_ref.a + 0x10)
            except Exception:
                continue
            cs = _find_card_strip_on_go(ctx, ngo)
            if cs is None:
                continue
            bd = cs.try_get("m_BaseData")
            btn = cs.try_get("m_ImageCardButton")
            if not isinstance(bd, OwnedRef) or not isinstance(btn, OwnedRef):
                continue
            cid = bd.try_get("CardID")
            if not isinstance(cid, int) or cid <= 0:
                continue
            vp = _vp_center(btn)
            if vp is None:
                continue
            inv = bd.try_get("Inventory", 0)
            rar = bd.try_get("Rarity", 0)
            raw_strips.append(
                (
                    vp[0],
                    vp[1],
                    cid,
                    int(inv) if isinstance(inv, int) else 0,
                    int(rar) if isinstance(rar, int) else 0,
                    btn,
                )
            )

        # Sort visually top-to-bottom, left-to-right
        raw_strips.sort(key=lambda t: (-int(round(t[1] / 40.0)), int(round(t[0]))))

        out: List[VisibleCollectionCard] = []
        for idx, (ux, uy, cid, inv, rar, btn) in enumerate(raw_strips):
            info = self.db.get_by_cid(cid)
            cn_name = info.name if info else (game_names.get(cid) or tr("card.number", cid=cid))
            gname = game_names.get(cid, "")
            h = owned_details.get(cid)
            owned = int(h.get("tn", 0)) if h else inv
            rar_id = rar or (int(h.get("r", 0)) if h else 0) or rare_map.get(cid, 0)
            lim = rules.limit_for(cid)
            out.append(
                VisibleCollectionCard(
                    index=idx,
                    cid=cid,
                    cn_name=cn_name,
                    game_name=gname,
                    rarity=_rarity_label(rar_id),
                    rarity_id=rar_id,
                    owned=owned,
                    limit=lim,
                    banlist_tag=_banlist_tag(lim),
                    x=ux,
                    y=uy,
                    btn_ptr=btn.a,
                    btn_ref=btn,
                )
            )
        return out

    def _read_show_unowned(self, ctx: OwnedContext, vc: OwnedRef) -> Optional[bool]:
        cv = vc.try_get("m_CollectionView")
        if not isinstance(cv, OwnedRef):
            return None
        fsa = cv.try_get("m_FilterAndSearchArea")
        if not isinstance(fsa, OwnedRef):
            return None
        img_on = fsa.try_get("m_NotOwnButtonImageOn")
        if isinstance(img_on, OwnedRef):
            go = go_from_component(ctx, img_on)
            if go:
                return go_is_active(ctx, go)
        return None

    def _read_search_keyword(self, vc: OwnedRef) -> str:
        kw = vc.try_get("m_CardListSearchKeyword")
        if isinstance(kw, str) and kw:
            return kw
        cv = vc.try_get("m_CollectionView")
        if isinstance(cv, OwnedRef):
            fsa = cv.try_get("m_FilterAndSearchArea")
            if isinstance(fsa, OwnedRef):
                inp = fsa.try_get("m_InputField")
                if isinstance(inp, OwnedRef):
                    tmp = inp.try_get("m_TMPInputFieldCache")
                    if isinstance(tmp, OwnedRef):
                        txt = tmp.try_get("m_Text")
                        if isinstance(txt, str):
                            return txt
        return ""

    def _read_selected_detail(
        self,
        ctx: OwnedContext,
        vc: OwnedRef,
        rules: RegulationRules,
        owned_details: Dict[int, Dict[str, int]],
        rare_map: Dict[int, int],
        game_names: Dict[int, str],
    ) -> Optional[SelectedCardDetail]:
        det = vc.try_get("m_DetailView")
        if not isinstance(det, OwnedRef):
            return None
        cid = det.try_get("m_CardID", 0)
        if not isinstance(cid, int) or cid <= 0:
            return None
        det_rar = det.try_get("m_Rarity", 0)
        h = owned_details.get(cid)
        owned = int(h.get("tn", 0)) if h else 0
        dismantleable = (
            (int(h.get("n", 0)) + int(h.get("p1n", 0)) + int(h.get("p2n", 0)))
            if h
            else 0
        )
        rar_id = (
            (int(det_rar) if isinstance(det_rar, int) and det_rar > 0 else 0)
            or (int(h.get("r", 0)) if h else 0)
            or rare_map.get(cid, 0)
        )
        info = self.db.get_by_cid(cid)
        cn_name = info.name if info else (game_names.get(cid) or tr("card.number", cid=cid))
        gname = game_names.get(cid, "")
        lim = rules.limit_for(cid)

        can_add = False
        can_remove = False
        can_craft = False
        can_dismantle = False
        ma = det.try_get("m_MenuArea")
        if isinstance(ma, OwnedRef):
            can_add = _button_interactable(ctx, ma.try_get("m_AddCardButton"))
            can_remove = _button_interactable(ctx, ma.try_get("m_RemoveCardButton"))
            can_craft = _craft_widget_interactable(ctx, ma.try_get("m_CraftCreateButton"))
            can_dismantle = _craft_widget_interactable(
                ctx, ma.try_get("m_CraftDismantleButton")
            )

        return SelectedCardDetail(
            cid=cid,
            cn_name=cn_name,
            game_name=gname,
            rarity=_rarity_label(rar_id),
            rarity_id=rar_id,
            owned=owned,
            dismantleable=dismantleable,
            limit=lim,
            banlist_tag=_banlist_tag(lim),
            can_add=can_add,
            can_remove=can_remove,
            can_craft=can_craft,
            can_dismantle=can_dismantle,
        )

    def get_editor_state(self, pid: Optional[int] = None) -> DeckEditorState:
        """Read full live state of DeckEditViewController2 (deck, audit, collection grid, detail view, CP)."""
        ctx, err = self._connect_ctx(pid)
        if ctx is None:
            return DeckEditorState(ok=False, in_editor=False, error=err)

        try:
            s_data = self._get_s_data(ctx)
            game_lang = self._read_game_lang(s_data)
            _gf, _gp, cp = self._read_items_cp_gems(s_data)
            vc = self._find_deck_editor_vc(ctx)
            if vc is None:
                ui = self.actuator.read_ui(include_duel_field=False)
                return DeckEditorState(
                    ok=False,
                    in_editor=False,
                    top_view=ui.top_view,
                    game_lang=game_lang,
                    cp=cp,
                    error=tr("deck.editor_not_open", top_view=ui.top_view),
                )

            game_names = self._ensure_game_names(ctx, game_lang)
            rare_map = self._ensure_card_rare_map(ctx, s_data)
            self._ensure_craft_rates(s_data)
            owned_details = self._read_owned_details(ctx, s_data)
            owned_map = {cid: int(d.get("tn", 0)) for cid, d in owned_details.items()}

            deck_id = int(vc.try_get("m_DeckID", 0) or 0)
            deck_name = str(vc.try_get("m_DeckName", "") or "")
            reg_id = int(vc.try_get("m_RegulationID", DEFAULT_REGULATION_ID) or DEFAULT_REGULATION_ID)
            rules = self._read_regulation_from_s_data(s_data, reg_id=reg_id)

            main_cids, extra_cids = self._read_live_deck_cids(vc)
            main_entries = self._build_deck_entries(
                main_cids, "main", rules, owned_details, rare_map, game_names
            )
            extra_entries = self._build_deck_entries(
                extra_cids, "extra", rules, owned_details, rare_map, game_names
            )
            audit = self.audit_deck(
                main_cids, extra_cids, reg_id=reg_id, owned_map=owned_map
            )
            search_kw = self._read_search_keyword(vc)
            show_unowned = self._read_show_unowned(ctx, vc)
            visible_coll = self._read_visible_collection(
                ctx, vc, rules, owned_details, rare_map, game_names
            )
            selected = self._read_selected_detail(
                ctx, vc, rules, owned_details, rare_map, game_names
            )

            return DeckEditorState(
                ok=True,
                in_editor=True,
                top_view="DeckEditViewController2",
                game_lang=game_lang,
                deck_id=deck_id,
                deck_name=deck_name,
                regulation_id=reg_id,
                main_count=len(main_cids),
                extra_count=len(extra_cids),
                main_cards=main_entries,
                extra_cards=extra_entries,
                audit=audit,
                search_keyword=search_kw,
                show_unowned=show_unowned,
                visible_collection=visible_coll,
                selected_card=selected,
                cp=cp,
            )
        except Exception as exc:
            return DeckEditorState(
                ok=False, in_editor=False, error=tr("deck.editor_failed", exc=exc)
            )

    # ------------------------------------------------------------------
    # Pointer-Verified Deck Editor Automation Helpers
    # ------------------------------------------------------------------

    def _require_window(self) -> Tuple[Optional[int], str]:
        if not IS_WINDOWS:
            return None, tr("deck.windows_only")
        ok, err = self.reader.ensure_connected()
        if not ok or self.reader._pid is None:
            return None, err or tr("act.not_connected")
        hwnd = self.actuator.win.find_window(self.reader._pid)
        if not hwnd:
            return None, tr("act.no_window", pid=self.reader._pid)
        return hwnd, ""

    def _click_selection_btn(
        self,
        hwnd: int,
        btn: OwnedRef,
        label: str,
        steps: List[str],
        right_click: bool = False,
        strict_hover: bool = True,
        post_wait: float = 0.25,
    ) -> Tuple[bool, str]:
        """Pointer-verified left or right click on a SelectionButton."""
        if not right_click:
            return self.actuator._click_button(
                hwnd, btn, label, steps, strict_hover=strict_hover, post_wait=post_wait
            )

        _, _, cw, ch = self.actuator.win.get_client_geometry(hwnd)
        center = _vp_center(btn)
        if center is None:
            return False, tr("act.button_no_position", label=label)
        ux, uy = center
        wx, wy, cw, ch = self.actuator._unity_to_screen(hwnd, ux, uy)
        if not (0 <= ux <= cw and 0 <= uy <= ch):
            return False, tr("act.button_off_screen", label=label, ux=ux, uy=uy, cw=cw, ch=ch)

        self.actuator.win.ensure_foreground(hwnd)
        offsets = [(0, 0), (4, 0), (-4, 0), (0, -4), (0, 4)]
        matched = False
        pointed = 0
        used_xy = (wx, wy)
        for dx, dy in offsets:
            tx, ty = wx + dx, wy + dy
            self.actuator.win.move_to(tx, ty)
            deadline = time.monotonic() + (0.28 if (dx, dy) == (0, 0) else 0.14)
            while time.monotonic() < deadline:
                time.sleep(0.04)
                pointed = self.actuator._get_pointed_addr()
                if pointed == btn.a:
                    matched = True
                    used_xy = (tx, ty)
                    break
            if matched:
                break

        if not matched and strict_hover:
            return (
                False,
                tr(
                    "deck.right_hover_miss",
                    label=label,
                    a=hex(btn.a),
                    pointed=hex(pointed) if pointed else 'None',
                    wx=wx,
                    wy=wy,
                ),
            )

        self.actuator.win.right_click()
        steps.append(
            f"right_click[{label}]@{used_xy[0]},{used_xy[1]}(hover={'ok' if matched else 'unverified'})"
        )
        if post_wait > 0:
            time.sleep(post_wait)
        return True, ""

    def _dismiss_tutorial_popups(
        self, hwnd: int, steps: List[str], max_attempts: int = 4
    ) -> None:
        """Auto-dismiss first-time MDMarkupAssetViewController / tutorial popups if present."""
        for _ in range(max_attempts):
            ui = self.actuator.read_ui(include_duel_field=False)
            if not ui.connected:
                return
            is_tutorial = any(
                "MDMarkupAssetViewController" in v or "Tutorial" in v
                for v in (ui.dialog_stack + ui.content_stack[-1:])
            )
            if not is_tutorial:
                return
            btn = next(
                (
                    b
                    for b in ui.buttons
                    if button_has(b, ("close", "ok", "next", "skip", "关闭", "确认", "确定", "跳过"), in_path=True)
                ),
                None,
            )
            if btn is None and ui.buttons:
                btn = ui.buttons[0]
            if btn is not None and btn.btn_ref is not None:
                self._click_selection_btn(
                    hwnd, btn.btn_ref, f"DismissTutorial({btn.label})", steps, strict_hover=False, post_wait=0.45
                )
            else:
                send_custom_input(hwnd, "key", key="ESC", post_wait_ms=400)
                steps.append("key[ESC_tutorial]")

    def _find_deck_card_button(self, vc: OwnedRef, target_cid: int) -> Optional[OwnedRef]:
        """Locate a DeckCard's m_ImageCardButton for target_cid in mainDeckCards / extraDeckCards."""
        dv = vc.try_get("m_DeckView")
        if not isinstance(dv, OwnedRef):
            return None
        for list_field in ("mainDeckCards", "extraDeckCards"):
            lst = dv.try_get(list_field)
            if not isinstance(lst, OwnedRef):
                continue
            for dc in lst.as_list(100):
                if not isinstance(dc, OwnedRef):
                    continue
                bd = dc.try_get("m_BaseData")
                if not isinstance(bd, OwnedRef):
                    continue
                if bd.try_get("CardID") == target_cid:
                    btn = dc.try_get("m_ImageCardButton")
                    if isinstance(btn, OwnedRef) and _vp_center(btn) is not None:
                        return btn
        return None

    def _find_collection_card_button(
        self, ctx: OwnedContext, vc: OwnedRef, target_cid: int
    ) -> Optional[OwnedRef]:
        """Locate a visible CardStrip's m_ImageCardButton for target_cid in m_ActiveEntityList."""
        cv = vc.try_get("m_CollectionView")
        if not isinstance(cv, OwnedRef):
            return None
        cla = cv.try_get("m_CardListArea")
        if not isinstance(cla, OwnedRef):
            return None
        epc = cla.try_get("entityPoolController")
        if not isinstance(epc, OwnedRef):
            return None
        ael = epc.try_get("m_ActiveEntityList")
        if not isinstance(ael, OwnedRef):
            return None
        for go_ref in ael.as_list(200):
            if not isinstance(go_ref, OwnedRef) or not go_ref.a:
                continue
            try:
                ngo = ctx.ptr(go_ref.a + 0x10)
            except Exception:
                continue
            cs = _find_card_strip_on_go(ctx, ngo)
            if cs is None:
                continue
            bd = cs.try_get("m_BaseData")
            if isinstance(bd, OwnedRef) and bd.try_get("CardID") == target_cid:
                btn = cs.try_get("m_ImageCardButton")
                if isinstance(btn, OwnedRef) and _vp_center(btn) is not None:
                    return btn
        return None

    def _count_cid_in_live_deck(self, target_cid: int) -> int:
        ctx, _err = self._connect_ctx()
        if ctx is None:
            return -1
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return -1
        m_ids, e_ids = self._read_live_deck_cids(vc)
        return m_ids.count(target_cid) + e_ids.count(target_cid)

    def _choose_search_text(self, query: str, game_lang: str) -> Tuple[str, Optional[Tuple[int, str, str]]]:
        """Choose the optimal search keyword in the game's active UI language."""
        q = (query or "").strip()
        if not q:
            return "", None
        resolved = self.resolve_card(q)
        if resolved is None:
            return q, None
        cid, cn_name, game_name = resolved
        is_zh_game = game_lang.lower().startswith("zh")
        if q.isdigit():
            return (game_name or cn_name), resolved
        if _CJK_RE.search(q) and not is_zh_game and game_name:
            return game_name, resolved
        # If user gave an exact match (CN or game language), prefer game_name when available
        if game_name and (q.lower() == game_name.lower() or q == cn_name):
            return game_name, resolved
        # Found through a name in another language, which the game's own search would not know
        if game_name and q.lower() not in game_name.lower() and q.lower() not in cn_name.lower():
            return game_name, resolved
        return q, resolved

    def _wait_editor_loaded(self, timeout_sec: float = 4.0) -> None:
        """Wait until DeckEditViewController2.m_DeckView finishes asynchronous card loading."""
        deadline = time.monotonic() + timeout_sec
        last_cnt: Optional[Tuple[int, int]] = None
        stable_ticks = 0
        while time.monotonic() < deadline:
            ctx, _ = self._connect_ctx()
            if ctx is None:
                return
            vc = self._find_deck_editor_vc(ctx)
            if vc is None:
                return
            dv = vc.try_get("m_DeckView")
            if isinstance(dv, OwnedRef):
                is_loading = bool(dv.try_get("isLoading", False))
                m_ids, e_ids = self._read_live_deck_cids(vc)
                cur_cnt = (len(m_ids), len(e_ids))
                if not is_loading:
                    if cur_cnt == last_cnt:
                        stable_ticks += 1
                        if stable_ticks >= 2:
                            return
                    else:
                        stable_ticks = 0
                last_cnt = cur_cnt
            time.sleep(0.12)

    def _resolve_deck_meta(
        self, deck_query: Optional[str]
    ) -> Tuple[Optional[DeckMeta], str]:
        summary = self.get_account_summary()
        if not summary.connected:
            return None, summary.error or tr("act.not_connected")
        if not summary.decks:
            return None, tr("deck.no_decks")
        q = (deck_query or "").strip()
        if not q:
            target = next((d for d in summary.decks if d.is_main), summary.decks[0])
            return target, ""
        if q.isdigit():
            tid = int(q)
            found = next((d for d in summary.decks if d.deck_id == tid), None)
            if found:
                return found, ""
        ql = q.lower()
        found = next((d for d in summary.decks if d.name.lower() == ql), None) or next(
            (d for d in summary.decks if ql in d.name.lower()), None
        )
        if found:
            return found, ""
        avail = ", ".join(f"{d.name}({d.deck_id})" for d in summary.decks[:12])
        return None, tr("deck.not_found", deck_query=deck_query, avail=avail)

    def _dismiss_common_popups_and_sheets(
        self, hwnd: int, steps: List[str], max_attempts: int = 5
    ) -> None:
        """Dismiss tutorial popups, season banners, or open ActionSheets cleanly."""
        for _ in range(max_attempts):
            ui = self.actuator.read_ui(include_duel_field=False)
            if not ui.connected:
                return
            top = ui.top_view
            if "MDMarkupAssetViewController" in top or "Tutorial" in top or "ColosseumStartViewController" in top:
                btn = next(
                    (
                        b
                        for b in ui.buttons
                        if button_has(b, ("close", "ok", "skip", "关闭", "确定", "跳过"))
                    ),
                    None,
                ) or next(
                    (
                        b
                        for b in ui.buttons
                        if "next" in b.go_path.lower() or "确认" in b.match_label
                    ),
                    None,
                )
                if btn is None and ui.buttons:
                    btn = ui.buttons[0]
                if btn is not None and btn.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, btn.btn_ref, f"Dismiss({btn.label})", steps, strict_hover=False, post_wait=0.45
                    )
                    continue
                break
            if "ActionSheetViewController" in ui.dialog_stack or "ActionSheet" in top:
                cancel_b = next(
                    (
                        b
                        for b in ui.buttons
                        if ("cancel" in b.match_label.lower() or "取消" in b.match_label)
                        and "block" not in b.go_path.lower()
                        and "closebutton" not in b.go_path.lower()
                    ),
                    None,
                )
                if cancel_b is not None and cancel_b.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, cancel_b.btn_ref, f"CancelSheet({cancel_b.label})", steps, post_wait=0.45
                    )
                    continue
                break
            break

    def _navigate_to_home(self, hwnd: int, steps: List[str]) -> Tuple[bool, str]:
        """Navigate back to HomeViewController (refuses to exit DeckEditViewController2 unsafely)."""
        ctx, err = self._connect_ctx()
        if ctx is None:
            return False, err
        if self._find_deck_editor_vc(ctx) is not None:
            return False, tr("nav.leave_editor_save_exit")

        for _ in range(6):
            self._dismiss_common_popups_and_sheets(hwnd, steps)
            ui = self.actuator.read_ui(include_duel_field=False)
            if not ui.connected:
                return False, ui.error or tr("nav.ui_failed")
            if ui.in_duel:
                return False, tr("nav.in_duel")
            if ui.top_view == "HomeViewController" and not ui.dialog_stack:
                if ui.buttons:
                    return True, ""
                # Wait briefly for Home buttons to finish fading in
                wait_dl = time.monotonic() + 4.0
                while time.monotonic() < wait_dl:
                    time.sleep(0.2)
                    ui_w = self.actuator.read_ui(include_duel_field=False)
                    if ui_w.top_view == "HomeViewController" and ui_w.buttons:
                        return True, ""
                return True, ""
            back_btn = next(
                (b for b in ui.buttons if "BackButton" in b.go_path or "ButtonBack" in b.go_path),
                None,
            )
            if back_btn is None or back_btn.btn_ref is None:
                return False, tr("nav.no_way_home", top_view=ui.top_view)
            ok_b, err_b = self._click_selection_btn(
                hwnd, back_btn.btn_ref, f"Back({ui.top_view})", steps, post_wait=0.55
            )
            if not ok_b:
                return False, err_b
            # Wait for transition to settle before next check
            t_dl = time.monotonic() + 4.0
            while time.monotonic() < t_dl:
                time.sleep(0.2)
                ui_t = self.actuator.read_ui(include_duel_field=False)
                if ui_t.top_view != ui.top_view and ui_t.buttons:
                    break

        ui_end = self.actuator.read_ui(include_duel_field=False)
        if ui_end.top_view == "HomeViewController":
            return True, ""
        return False, tr("nav.home_timeout", top_view=ui_end.top_view)

    def _navigate_to_deck_select(self, hwnd: int, steps: List[str]) -> Tuple[bool, str]:
        """Ensure game is on DeckSelectViewController2 (with no modal sheet open)."""
        ctx, err = self._connect_ctx()
        if ctx is None:
            return False, err
        if self._find_deck_editor_vc(ctx) is not None:
            return False, tr("nav.leave_editor")

        self._dismiss_common_popups_and_sheets(hwnd, steps)
        ui = self.actuator.read_ui(include_duel_field=False)
        if not ui.connected:
            return False, ui.error or tr("nav.ui_failed")

        # If on DeckBrowserViewController (child of DeckSelect), just click Back once
        if "DeckBrowserViewController" in ui.content_stack and "DeckSelectViewController2" in ui.content_stack:
            back_btn = next((b for b in ui.buttons if "BackButton" in b.go_path), None)
            if back_btn is not None and back_btn.btn_ref is not None:
                self._click_selection_btn(hwnd, back_btn.btn_ref, "BackToDeckSelect", steps, post_wait=0.6)
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    ui = self.actuator.read_ui(include_duel_field=False)
                    if ui.top_view == "DeckSelectViewController2" and ui.buttons:
                        return True, ""
                    time.sleep(0.2)

        if ui.top_view == "DeckSelectViewController2" and not ui.dialog_stack:
            return True, ""

        # Otherwise return to Home first, then click DECK
        ok_h, err_h = self._navigate_to_home(hwnd, steps)
        if not ok_h:
            return False, err_h

        ui = self.actuator.read_ui(include_duel_field=False)
        deck_btn = next(
            (
                b
                for b in ui.buttons
                if b.match_label.strip().upper() == "DECK"
                or "DECK" in [t.strip().upper() for t in b.texts]
                or "卡组" in b.match_label
                or "牌组" in b.match_label
                or "deckbutton" in b.go_path.lower()
                or "btndeck" in b.go_path.lower()
            ),
            None,
        )
        if deck_btn is None or deck_btn.btn_ref is None:
            return False, tr("nav.no_deck_button")
        ok1, err1 = self._click_selection_btn(
            hwnd, deck_btn.btn_ref, f"HomeDeck({deck_btn.label})", steps, post_wait=0.6
        )
        if not ok1:
            return False, err1

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            self._dismiss_common_popups_and_sheets(hwnd, steps)
            ui = self.actuator.read_ui(include_duel_field=False)
            if "DeckSelectViewController2" in ui.content_stack and not ui.dialog_stack and ui.buttons:
                return True, ""
            time.sleep(0.25)
        return False, tr("nav.deck_list_timeout")

    def _find_deck_select_vc(self, ctx: OwnedContext) -> Optional[OwnedRef]:
        try:
            cvcm = ctx.get_class("YgomGame.Menu.ContentViewControllerManager").try_get("Instance")
            if not isinstance(cvcm, OwnedRef):
                return None
            vs = cvcm.try_get("viewStack")
            if not isinstance(vs, OwnedRef):
                return None
            for vc in reversed(vs.as_list(25)):
                if isinstance(vc, OwnedRef) and "DeckSelectViewController2" in vc.class_name():
                    return vc
        except Exception:
            return None
        return None

    def _find_deck_box_button(
        self,
        ctx: OwnedContext,
        target_id: Optional[int],
        target_name: str,
        viewport: Tuple[float, float] = (3200.0, 1800.0),
    ) -> Optional[Tuple[OwnedRef, str]]:
        """Locate exact YgomGame.Deck.DeckBox.m_button by m_deckID (preferred) or m_deckName."""
        vc = self._find_deck_select_vc(ctx)
        if vc is None:
            return None
        duis = vc.try_get("m_DeckUIs")
        if not isinstance(duis, OwnedRef):
            return None
        cw, ch = viewport
        q_low = (target_name or "").strip().lower()
        name_exact: Optional[Tuple[OwnedRef, str]] = None
        name_sub: Optional[Tuple[OwnedRef, str]] = None
        for _k, db in duis.as_dict(60).items():
            if not isinstance(db, OwnedRef):
                continue
            did = db.try_get("m_deckID")
            dname = str(db.try_get("m_deckName", "") or "")
            btn = db.try_get("m_button")
            if not isinstance(btn, OwnedRef):
                continue
            c = _vp_center(btn)
            if c is None or not (5.0 < c[0] < cw - 5.0 and 5.0 < c[1] < ch - 5.0):
                continue
            if target_id is not None and isinstance(did, int) and did == target_id:
                return btn, (dname or f"Deck#{did}")
            if q_low and dname:
                if dname.lower() == q_low and name_exact is None:
                    name_exact = (btn, dname)
                elif q_low in dname.lower() and name_sub is None:
                    name_sub = (btn, dname)
        return name_exact or name_sub

    def _find_and_click_deck_in_select(
        self,
        hwnd: int,
        target_name: str,
        steps: List[str],
        target_id: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Find target deck button in DeckSelectViewController2 by deck_id/name (scrolling down if needed) and click it."""
        _, _, cw, ch = self.actuator.win.get_client_geometry(hwnd)
        vp = (float(cw), float(ch)) if cw > 0 and ch > 0 else (3200.0, 1800.0)
        q_low = target_name.strip().lower()
        for scroll_try in range(5):
            # 1. Exact DeckBox lookup via DeckSelectViewController2.m_DeckUIs (disambiguates duplicate names!)
            ctx, _ = self._connect_ctx()
            if ctx is not None:
                found_box = self._find_deck_box_button(ctx, target_id=target_id, target_name=target_name, viewport=vp)
                if found_box is not None:
                    btn, lbl = found_box
                    return self._click_selection_btn(
                        hwnd, btn, f"DeckBox({lbl}:{target_id or ''})", steps, post_wait=0.55
                    )

            # 2. Fallback to UI tree button match
            ui = self.actuator.read_ui(include_duel_field=False)
            deck_item = next(
                (
                    b
                    for b in ui.buttons
                    if q_low
                    and b.group == "DeckSelectGroup"
                    and (q_low == b.match_label.lower() or any(q_low == t.lower() for t in b.texts))
                ),
                None,
            )
            if deck_item is None and q_low:
                deck_item = next(
                    (
                        b
                        for b in ui.buttons
                        if b.group == "DeckSelectGroup"
                        and (q_low in b.match_label.lower() or any(q_low in t.lower() for t in b.texts))
                    ),
                    None,
                )
            if deck_item is not None and deck_item.btn_ref is not None:
                return self._click_selection_btn(
                    hwnd, deck_item.btn_ref, f"DeckItem({deck_item.label})", steps, post_wait=0.55
                )
            if scroll_try < 4:
                send_custom_input(hwnd, "scroll", x=0.5, y=0.5, delta=-5, steps=2, post_wait_ms=450)
                steps.append("scroll_down[DeckSelect]")

        ui = self.actuator.read_ui(include_duel_field=False)
        avail = ", ".join(b.label for b in ui.buttons if b.group == "DeckSelectGroup")[:180]
        return False, tr("nav.deck_not_listed", target_name=target_name, target_id=target_id, avail=avail)

    def _open_deck_browser(
        self, hwnd: int, deck_query: Optional[str], steps: List[str]
    ) -> Tuple[Optional[DeckMeta], str]:
        """Navigate to DeckBrowserViewController (View / Copy / Delete Deck) for deck_query."""
        meta, merr = self._resolve_deck_meta(deck_query)
        if meta is None:
            return None, merr

        ok_nav, err_nav = self._navigate_to_deck_select(hwnd, steps)
        if not ok_nav:
            return None, err_nav

        ok_clk, err_clk = self._find_and_click_deck_in_select(
            hwnd, meta.name, steps, target_id=meta.deck_id
        )
        if not ok_clk:
            return None, err_clk

        # Wait for ActionSheetViewController
        deadline = time.monotonic() + 8.0
        ui = self.actuator.read_ui(include_duel_field=False)
        while time.monotonic() < deadline:
            ui = self.actuator.read_ui(include_duel_field=False)
            if "DeckBrowserViewController" in ui.content_stack:
                return meta, ""
            if ("ActionSheetViewController" in ui.dialog_stack or "ActionSheet" in ui.top_view) and ui.buttons:
                break
            time.sleep(0.2)

        browser_btn = next(
            (
                b
                for b in ui.buttons
                if any(
                    k in b.match_label.lower()
                    for k in ("copy", "delete", "view /", "复制", "删除", "确认卡组", "コピー", "削除")
                )
            ),
            None,
        )
        if browser_btn is None or browser_btn.btn_ref is None:
            avail = ", ".join(b.label for b in ui.buttons)
            return None, tr("nav.no_browser_button", avail=avail)

        ok_br, err_br = self._click_selection_btn(
            hwnd, browser_btn.btn_ref, f"DeckBrowser({browser_btn.label})", steps, post_wait=0.6
        )
        if not ok_br:
            return None, err_br

        deadline2 = time.monotonic() + 10.0
        while time.monotonic() < deadline2:
            ui2 = self.actuator.read_ui(include_duel_field=False)
            if "DeckBrowserViewController" in ui2.content_stack and ui2.buttons:
                time.sleep(0.3)
                return meta, ""
            time.sleep(0.2)
        return None, tr("nav.browser_timeout", name=meta.name)

    def _parse_target_deck_spec(
        self, cards: Optional[List[Any]], ydk: Optional[str]
    ) -> Tuple[Dict[int, int], Dict[int, int], List[str]]:
        """Parse a YDK text and/or card list into (main_counts, extra_counts, unresolved)."""
        main_counts: Counter[int] = Counter()
        extra_counts: Counter[int] = Counter()
        unresolved: List[str] = []

        def _add_resolved(raw_query: str, qty: int, forced_section: Optional[str]) -> None:
            res = self.resolve_card(raw_query)
            if res is None:
                unresolved.append(raw_query)
                return
            cid = res[0]
            info = self.db.get_by_cid(cid)
            is_ext = (
                (forced_section == "extra")
                if forced_section in ("main", "extra")
                else bool(info and info.is_extra)
            )
            if is_ext:
                extra_counts[cid] += qty
            else:
                main_counts[cid] += qty

        if ydk and ydk.strip():
            sec = "main"
            for raw_line in ydk.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                low = line.lower()
                if low.startswith("#main"):
                    sec = "main"
                    continue
                if low.startswith("#extra"):
                    sec = "extra"
                    continue
                if low.startswith("!side") or low.startswith("#side"):
                    sec = "side"
                    continue
                if line.startswith("#") or line.startswith("!"):
                    continue
                if sec == "side":
                    continue
                _add_resolved(line, 1, forced_section=sec)

        if cards:
            for item in cards:
                if isinstance(item, dict):
                    q = str(item.get("card") or item.get("name") or item.get("cid") or "").strip()
                    qty = max(1, int(item.get("count", 1) or 1))
                    sec_hint = str(item.get("section", "") or "").strip().lower() or None
                    if q:
                        _add_resolved(q, qty, forced_section=sec_hint)
                    continue
                s = str(item or "").strip()
                if not s:
                    continue
                qty = 1
                q = s
                m_pre = re.match(r"^(\d+)\s*[xX×*]\s*(.+)$", s)
                m_suf = re.match(r"^(.+?)\s*[xX×*]\s*(\d+)$", s)
                # Up to 3 copies only, so "7 Colored Fish" stays a card name.
                m_plain = re.match(r"^([1-3])\s+(.+)$", s)
                if m_pre:
                    qty = max(1, int(m_pre.group(1)))
                    q = m_pre.group(2).strip()
                elif m_suf:
                    q = m_suf.group(1).strip()
                    qty = max(1, int(m_suf.group(2)))
                elif m_plain:
                    qty = int(m_plain.group(1))
                    q = m_plain.group(2)
                _add_resolved(q, qty, forced_section=None)

        return dict(main_counts), dict(extra_counts), unresolved

    # ------------------------------------------------------------------
    # Public Live Deck Editor Actions
    # ------------------------------------------------------------------

    def edit_action(
        self,
        action: str,
        deck_query: Optional[str] = None,
        query: Optional[str] = None,
        card: Optional[str] = None,
        count: int = 1,
        show_unowned: Optional[bool] = None,
        allow_unowned: bool = True,
        confirm: bool = False,
        discard: bool = False,
        name: Optional[str] = None,
        cards: Optional[List[Any]] = None,
        ydk: Optional[str] = None,
        allow_royal: bool = False,
    ) -> DeckActionResult:
        """Execute a live Deck Editor / Deck Management action with pointer verification.

        Supported actions:
        - "open_deck": navigate from Home/DeckSelect into DeckEditViewController2 for deck_query.
        - "create_deck": create a new empty deck in DeckSelectViewController2 (optional name).
        - "copy_deck": copy an existing deck via DeckBrowserViewController (optional name).
        - "delete_deck": delete a deck via DeckBrowserViewController (dry-run unless confirm=True).
        - "rename_deck": rename the currently open deck in DeckEditViewController2.
        - "reset_deck": clear all cards in the currently open deck (dry-run unless confirm=True).
        - "set_active_deck": set Standard/Ranked/Casual active main deck via Colosseum -> Change Decks.
        - "sync_deck": diff & batch-sync current editor deck to target cards list / YDK text (dry-run unless confirm=True).
        - "dismantle_excess": preview or execute Dismantle All Extra Cards (>3 copies, dry-run unless confirm=True).
        - "search": type query (auto-translated to active game language) into collection search bar.
        - "clear_search": click Clear button on collection search/filter bar.
        - "toggle_unowned": toggle or enforce show_unowned state via m_NotOwnButton.
        - "add_card": find/search card and add `count` copies to deck (verified in m_DeckView).
        - "remove_card": remove `count` copies of card from deck (verified in m_DeckView).
        - "clear_illegal": audit current deck and remove all forbidden/excess/unowned copies.
        - "select_card": click card to load into m_DetailView and inspect Craft/Dismantle state.
        - "craft_card": craft `count` copies (dry-run preview unless confirm=True).
        - "dismantle_card": dismantle `count` copies (dry-run preview unless confirm=True).
        - "save": click SAVE button and confirm any notice dialog.
        - "exit": click Back button (only discards unsaved changes if discard=True).
        """
        act = (action or "").strip().lower()
        hwnd, werr = self._require_window()
        if hwnd is None:
            return DeckActionResult(ok=False, action=act, message=werr)

        steps: List[str] = []

        if act == "open_deck":
            return self._act_open_deck(hwnd, deck_query=deck_query, steps=steps)
        if act == "create_deck":
            return self._act_create_deck(hwnd, name=name, steps=steps)
        if act == "copy_deck":
            return self._act_copy_deck(hwnd, deck_query=deck_query, name=name, steps=steps)
        if act == "delete_deck":
            return self._act_delete_deck(hwnd, deck_query=deck_query, confirm=confirm, steps=steps)
        if act == "rename_deck":
            return self._act_rename_deck(hwnd, name=name or query or "", steps=steps)
        if act == "reset_deck":
            return self._act_reset_deck(hwnd, confirm=confirm, steps=steps)
        if act == "set_active_deck":
            return self._act_set_active_deck(hwnd, deck_query=deck_query, steps=steps)
        if act == "sync_deck":
            return self._act_sync_deck(
                hwnd,
                cards=cards,
                ydk=ydk,
                allow_unowned=allow_unowned,
                confirm=confirm,
                steps=steps,
            )
        if act == "dismantle_excess":
            return self._act_dismantle_excess(hwnd, confirm=confirm, steps=steps)
        if act == "search":
            return self._act_search(hwnd, query=query or card or "", steps=steps)
        if act == "clear_search":
            return self._act_clear_search(hwnd, steps=steps)
        if act == "toggle_unowned":
            return self._act_toggle_unowned(hwnd, show_unowned=show_unowned, steps=steps)
        if act == "add_card":
            return self._act_add_card(
                hwnd,
                card=card or query or "",
                count=max(1, int(count)),
                allow_unowned=allow_unowned,
                steps=steps,
            )
        if act == "remove_card":
            return self._act_remove_card(
                hwnd, card=card or query or "", count=max(1, int(count)), steps=steps
            )
        if act == "clear_illegal":
            return self._act_clear_illegal(hwnd, steps=steps)
        if act == "select_card":
            return self._act_select_card(hwnd, card=card or query or "", steps=steps)
        if act == "craft_card":
            return self._act_craft_or_dismantle(
                hwnd,
                is_craft=True,
                card=card or query or "",
                count=max(1, int(count)),
                confirm=confirm,
                steps=steps,
            )
        if act == "dismantle_card":
            return self._act_craft_or_dismantle(
                hwnd,
                is_craft=False,
                card=card or query or "",
                count=max(1, int(count)),
                confirm=confirm,
                steps=steps,
                allow_royal=allow_royal,
            )
        if act == "save":
            return self._act_save(hwnd, steps=steps)
        if act == "exit":
            return self._act_exit(hwnd, discard=discard, steps=steps)

        return DeckActionResult(
            ok=False,
            action=act,
            message=(
                tr("deck_edit.bad_action", action=action)
            ),
        )

    def _act_open_deck(
        self, hwnd: int, deck_query: Optional[str], steps: List[str]
    ) -> DeckActionResult:
        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="open_deck", message=err)

        # Resolve target deck name/id from account summary
        summary = self.get_account_summary()
        target_name = (deck_query or "").strip()
        target_id: Optional[int] = None
        if summary.connected and summary.decks:
            if not target_name:
                main_d = next((d for d in summary.decks if d.is_main), summary.decks[0])
                target_name = main_d.name
                target_id = main_d.deck_id
            elif target_name.isdigit():
                tid = int(target_name)
                found = next((d for d in summary.decks if d.deck_id == tid), None)
                if found:
                    target_name = found.name
                    target_id = found.deck_id
            else:
                tl = target_name.lower()
                found = next((d for d in summary.decks if d.name.lower() == tl), None) or next(
                    (d for d in summary.decks if tl in d.name.lower()), None
                )
                if found:
                    target_name = found.name
                    target_id = found.deck_id

        # Check if already in DeckEditViewController2
        ctx, _ = self._connect_ctx()
        vc = self._find_deck_editor_vc(ctx) if ctx is not None else None
        if vc is not None:
            cur_id = int(vc.try_get("m_DeckID", 0) or 0)
            cur_name = str(vc.try_get("m_DeckName", "") or "")
            if (
                not target_name
                or (target_id is not None and cur_id == target_id)
                or (target_name.lower() in cur_name.lower())
            ):
                return DeckActionResult(
                    ok=True,
                    action="open_deck",
                    message=tr("deck_edit.already_open", cur_name=cur_name, cur_id=cur_id),
                    steps=steps,
                    editor_state=self.get_editor_state(),
                )
            return DeckActionResult(
                ok=False,
                action="open_deck",
                message=(
                    tr("deck_edit.other_open", cur_name=cur_name, cur_id=cur_id)
                ),
                editor_state=self.get_editor_state(),
            )

        # Step 1 & 2: Navigate to DeckSelectViewController2 and click target deck (unless ActionSheet already open)
        ui = self.actuator.read_ui(include_duel_field=False)
        if "ActionSheetViewController" not in ui.dialog_stack:
            ok_nav, err_nav = self._navigate_to_deck_select(hwnd, steps)
            if not ok_nav:
                return DeckActionResult(ok=False, action="open_deck", message=err_nav, steps=steps)

            ok2, err2 = self._find_and_click_deck_in_select(
                hwnd, target_name, steps, target_id=target_id
            )
            if not ok2:
                return DeckActionResult(ok=False, action="open_deck", message=err2, steps=steps)

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                self._dismiss_tutorial_popups(hwnd, steps)
                ui = self.actuator.read_ui(include_duel_field=False)
                if "DeckEditViewController2" in ui.content_stack:
                    break
                if ("ActionSheetViewController" in ui.dialog_stack or "ActionSheet" in ui.top_view) and ui.buttons:
                    break
                time.sleep(0.2)

        # Step 3: ActionSheetViewController -> Edit Deck
        ui = self.actuator.read_ui(include_duel_field=False)
        if "DeckEditViewController2" not in ui.content_stack:
            edit_btn = next(
                (
                    b
                    for b in ui.buttons
                    if button_has(b, ("edit deck", "编辑卡组", "编辑牌组", "デッキ編集", "edit"))
                ),
                None,
            )
            if edit_btn is not None and edit_btn.btn_ref is not None:
                ok3, err3 = self._click_selection_btn(
                    hwnd, edit_btn.btn_ref, f"EditDeck({edit_btn.label})", steps, post_wait=0.6
                )
                if not ok3:
                    return DeckActionResult(ok=False, action="open_deck", message=err3, steps=steps)

        # Step 4: Wait for DeckEditViewController2 & dismiss any first-time tutorial
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            self._dismiss_tutorial_popups(hwnd, steps)
            ctx, _ = self._connect_ctx()
            if ctx is not None and self._find_deck_editor_vc(ctx) is not None:
                time.sleep(0.35)
                self._dismiss_tutorial_popups(hwnd, steps)
                self._wait_editor_loaded(timeout_sec=4.0)
                state = self.get_editor_state()
                return DeckActionResult(
                    ok=True,
                    action="open_deck",
                    message=tr("deck_edit.opened", deck_name=state.deck_name, deck_id=state.deck_id),
                    steps=steps,
                    editor_state=state,
                )
            time.sleep(0.25)

        return DeckActionResult(
            ok=False,
            action="open_deck",
            message=tr("deck_edit.open_timeout", target_name=target_name),
            steps=steps,
        )

    def _act_create_deck(
        self, hwnd: int, name: Optional[str], steps: List[str]
    ) -> DeckActionResult:
        summary_before = self.get_account_summary()
        if summary_before.connected and summary_before.deck_max > 0 and summary_before.deck_count >= summary_before.deck_max:
            return DeckActionResult(
                ok=False,
                action="create_deck",
                message=tr("deck_edit.slots_full", deck_count=summary_before.deck_count, deck_max=summary_before.deck_max),
            )

        ok_nav, err_nav = self._navigate_to_deck_select(hwnd, steps)
        if not ok_nav:
            return DeckActionResult(ok=False, action="create_deck", message=err_nav, steps=steps)

        ui = self.actuator.read_ui(include_duel_field=False)
        # First empty Template(Clone)/Body card (top-left '+' slot) in DeckSelectGroup
        create_btn = next(
            (
                b
                for b in ui.buttons
                if b.group == "DeckSelectGroup"
                and "Template(Clone)/Body" in b.go_path
                and not b.texts
            ),
            None,
        )
        if create_btn is None:
            create_btn = next(
                (
                    b
                    for b in ui.buttons
                    if b.group == "DeckSelectGroup"
                    and any(k in b.match_label.lower() for k in ("new deck", "create", "新建"))
                ),
                None,
            )
        if create_btn is None or create_btn.btn_ref is None:
            return DeckActionResult(
                ok=False,
                action="create_deck",
                message=tr("deck_edit.no_new_button"),
                steps=steps,
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, create_btn.btn_ref, "CreateNewDeck(+)", steps, post_wait=0.6
        )
        if not ok1:
            return DeckActionResult(ok=False, action="create_deck", message=err1, steps=steps)

        deadline = time.monotonic() + 14.0
        entered = False
        clicked_sheet = False
        while time.monotonic() < deadline:
            self._dismiss_tutorial_popups(hwnd, steps)
            ctx, _ = self._connect_ctx()
            if ctx is not None and self._find_deck_editor_vc(ctx) is not None:
                entered = True
                break
            ui_now = self.actuator.read_ui(include_duel_field=False)
            if (
                not clicked_sheet
                and ("ActionSheetViewController" in ui_now.dialog_stack or "ActionSheet" in ui_now.top_view)
                and ui_now.buttons
            ):
                new_b = next(
                    (
                        b
                        for b in ui_now.buttons
                        if any(k in b.match_label.lower() for k in ("create new", "新建", "新規作成", "从头创建"))
                        and "copy" not in b.match_label.lower()
                        and "复制" not in b.match_label
                    ),
                    None,
                ) or next(
                    (
                        b
                        for b in ui_now.buttons
                        if "PositiveTemplate" in b.go_path
                    ),
                    None,
                )
                if new_b is not None and new_b.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, new_b.btn_ref, f"CreateNewOption({new_b.label})", steps, post_wait=0.6
                    )
                    clicked_sheet = True
                    continue
            time.sleep(0.25)

        if not entered:
            return DeckActionResult(
                ok=False,
                action="create_deck",
                message=tr("deck_edit.new_failed"),
                steps=steps,
            )

        time.sleep(0.3)
        self._wait_editor_loaded(timeout_sec=3.0)

        renamed_note = ""
        if name and name.strip():
            rres = self._act_rename_deck(hwnd, name=name.strip(), steps=steps)
            if rres.ok:
                renamed_note = tr("deck_edit.renamed_note", name=name.strip())
            else:
                renamed_note = tr("deck_edit.rename_failed_note", message=rres.message)

        state = self.get_editor_state()
        return DeckActionResult(
            ok=True,
            action="create_deck",
            message=tr("deck_edit.created", deck_id=state.deck_id, deck_name=state.deck_name, renamed_note=renamed_note),
            steps=steps,
            details={"deck_id": state.deck_id, "deck_name": state.deck_name},
            editor_state=state,
        )

    def _act_copy_deck(
        self, hwnd: int, deck_query: Optional[str], name: Optional[str], steps: List[str]
    ) -> DeckActionResult:
        summary_before = self.get_account_summary()
        if not summary_before.connected:
            return DeckActionResult(ok=False, action="copy_deck", message=summary_before.error)
        if summary_before.deck_max > 0 and summary_before.deck_count >= summary_before.deck_max:
            return DeckActionResult(
                ok=False,
                action="copy_deck",
                message=tr(
                    "deck_edit.slots_full_copy",
                    deck_count=summary_before.deck_count,
                    deck_max=summary_before.deck_max,
                ),
            )
        before_ids = {d.deck_id for d in summary_before.decks}

        meta, berr = self._open_deck_browser(hwnd, deck_query, steps)
        if meta is None:
            return DeckActionResult(ok=False, action="copy_deck", message=berr, steps=steps)

        ui = self.actuator.read_ui(include_duel_field=False)
        copy_btn = next(
            (
                b
                for b in ui.buttons
                if "CopyButton" in b.go_path
                or "copy deck" in b.match_label.lower()
                or "复制卡组" in b.match_label
                or "复制牌组" in b.match_label
                or "コピー" in b.match_label
            ),
            None,
        )
        if copy_btn is None or copy_btn.btn_ref is None:
            return DeckActionResult(
                ok=False,
                action="copy_deck",
                message=tr("deck_edit.no_copy_button"),
                steps=steps,
            )

        ok_cp, err_cp = self._click_selection_btn(
            hwnd, copy_btn.btn_ref, f"CopyDeck({meta.name})", steps, post_wait=0.6
        )
        if not ok_cp:
            return DeckActionResult(ok=False, action="copy_deck", message=err_cp, steps=steps)

        # Handle confirmation dialog, editor entry, or return to DeckSelect
        new_deck_id: Optional[int] = None
        new_deck_name: str = ""
        in_editor = False
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            ctx, _ = self._connect_ctx()
            if ctx is not None and self._find_deck_editor_vc(ctx) is not None:
                in_editor = True
                break
            ui_now = self.actuator.read_ui(include_duel_field=False)
            if ui_now.dialog_stack and ui_now.buttons:
                ok_btn = next(
                    (
                        b
                        for b in ui_now.buttons
                        if button_has(b, ("yes", "ok", "copy", "确定", "确认", "复制", "是"))
                    ),
                    None,
                )
                if ok_btn is None and len(ui_now.buttons) == 1:
                    ok_btn = ui_now.buttons[0]
                elif ok_btn is None and len(ui_now.buttons) >= 2:
                    ok_btn = max(ui_now.buttons, key=lambda b: b.x)
                if ok_btn is not None and ok_btn.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, ok_btn.btn_ref, f"CopyConfirm({ok_btn.label})", steps, post_wait=0.6
                    )
                    continue
            sum_now = self.get_account_summary()
            if sum_now.connected:
                added = [d for d in sum_now.decks if d.deck_id not in before_ids]
                if added and not ui_now.dialog_stack:
                    new_deck_id = added[0].deck_id
                    new_deck_name = added[0].name
                    break
            time.sleep(0.25)

        if in_editor:
            self._wait_editor_loaded(timeout_sec=4.0)
            if name and name.strip():
                self._act_rename_deck(hwnd, name=name.strip(), steps=steps)
            state = self.get_editor_state()
            return DeckActionResult(
                ok=True,
                action="copy_deck",
                message=tr("deck_edit.copied_open", name=meta.name, deck_id=state.deck_id, deck_name=state.deck_name),
                steps=steps,
                details={"source_deck_id": meta.deck_id, "new_deck_id": state.deck_id, "new_deck_name": state.deck_name},
                editor_state=state,
            )

        if new_deck_id is None:
            sum_after = self.get_account_summary()
            added = [d for d in sum_after.decks if d.deck_id not in before_ids] if sum_after.connected else []
            if added:
                new_deck_id = added[0].deck_id
                new_deck_name = added[0].name

        if new_deck_id is not None:
            if name and name.strip():
                # Open the copied deck in editor and rename + save if requested
                open_r = self._act_open_deck(hwnd, deck_query=str(new_deck_id), steps=steps)
                if open_r.ok:
                    self._act_rename_deck(hwnd, name=name.strip(), steps=steps)
                    self._act_save(hwnd, steps=steps)
                    st = self.get_editor_state()
                    return DeckActionResult(
                        ok=True,
                        action="copy_deck",
                        message=tr("deck_edit.copied_saved", name=meta.name, deck_name=st.deck_name, new_deck_id=new_deck_id),
                        steps=steps,
                        details={"source_deck_id": meta.deck_id, "new_deck_id": new_deck_id, "new_deck_name": st.deck_name},
                        editor_state=st,
                    )
            return DeckActionResult(
                ok=True,
                action="copy_deck",
                message=tr("deck_edit.copied", name=meta.name, new_deck_name=new_deck_name, new_deck_id=new_deck_id),
                steps=steps,
                details={"source_deck_id": meta.deck_id, "new_deck_id": new_deck_id, "new_deck_name": new_deck_name},
            )

        return DeckActionResult(
            ok=False,
            action="copy_deck",
            message=tr("deck_edit.copy_unconfirmed", name=meta.name),
            steps=steps,
        )

    def _act_delete_deck(
        self, hwnd: int, deck_query: Optional[str], confirm: bool, steps: List[str]
    ) -> DeckActionResult:
        if not (deck_query or "").strip():
            return DeckActionResult(
                ok=False, action="delete_deck", message=tr("deck_edit.delete_needs_deck")
            )
        meta, merr = self._resolve_deck_meta(deck_query)
        if meta is None:
            return DeckActionResult(ok=False, action="delete_deck", message=merr)

        preview = {
            "deck_id": meta.deck_id,
            "name": meta.name,
            "is_main": meta.is_main,
            "regulation_id": meta.regulation_id,
        }
        if not confirm:
            main_warn = tr("deck_edit.is_main_warning") if meta.is_main else ""
            return DeckActionResult(
                ok=True,
                action="delete_deck",
                dry_run=True,
                message=(
                    tr("deck_edit.delete_preview", name=meta.name, deck_id=meta.deck_id, main_warn=main_warn)
                ),
                details=preview,
            )

        meta2, berr = self._open_deck_browser(hwnd, str(meta.deck_id), steps)
        if meta2 is None:
            return DeckActionResult(ok=False, action="delete_deck", message=berr, steps=steps)

        ui = self.actuator.read_ui(include_duel_field=False)
        del_btn = next(
            (
                b
                for b in ui.buttons
                if "DeleteButton" in b.go_path
                or "delete deck" in b.match_label.lower()
                or "删除卡组" in b.match_label
                or "删除牌组" in b.match_label
                or "削除" in b.match_label
            ),
            None,
        )
        if del_btn is None or del_btn.btn_ref is None:
            return DeckActionResult(
                ok=False,
                action="delete_deck",
                message=tr("deck_edit.no_delete_button"),
                steps=steps,
            )

        ok_del, err_del = self._click_selection_btn(
            hwnd, del_btn.btn_ref, f"DeleteDeck({meta.name})", steps, post_wait=0.55
        )
        if not ok_del:
            return DeckActionResult(ok=False, action="delete_deck", message=err_del, steps=steps)

        # Confirm deletion dialogs until deck_id disappears from account summary
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            ui_now = self.actuator.read_ui(include_duel_field=False)
            if ui_now.dialog_stack and ui_now.buttons:
                conf_btn = next(
                    (
                        b
                        for b in ui_now.buttons
                        if button_has(b, ("yes", "delete", "ok", "删除", "确定", "确认", "是"))
                        and "cancel" not in b.match_label.lower()
                        and "no" != b.match_label.strip().lower()
                    ),
                    None,
                )
                if conf_btn is None and len(ui_now.buttons) == 1:
                    conf_btn = ui_now.buttons[0]
                elif conf_btn is None and len(ui_now.buttons) >= 2:
                    conf_btn = max(ui_now.buttons, key=lambda b: b.x)
                if conf_btn is not None and conf_btn.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, conf_btn.btn_ref, f"ConfirmDelete({conf_btn.label})", steps, post_wait=0.6
                    )
                    continue
            sum_now = self.get_account_summary()
            if sum_now.connected and all(d.deck_id != meta.deck_id for d in sum_now.decks):
                return DeckActionResult(
                    ok=True,
                    action="delete_deck",
                    message=tr("deck_edit.deleted", name=meta.name, deck_id=meta.deck_id, deck_count=sum_now.deck_count),
                    steps=steps,
                    details={"deleted_deck_id": meta.deck_id, "deleted_name": meta.name, "remaining_decks": sum_now.deck_count},
                )
            time.sleep(0.25)

        return DeckActionResult(
            ok=False,
            action="delete_deck",
            message=tr("deck_edit.delete_unconfirmed", name=meta.name, deck_id=meta.deck_id),
            steps=steps,
        )

    def _act_rename_deck(
        self, hwnd: int, name: str, steps: List[str]
    ) -> DeckActionResult:
        new_name = (name or "").strip()
        if not new_name:
            return DeckActionResult(ok=False, action="rename_deck", message=tr("deck_edit.rename_needs_name"))

        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="rename_deck", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="rename_deck", message=tr("deck_edit.no_editor"))

        dv = vc.try_get("m_DeckView")
        ha = dv.try_get("m_HeaderArea") if isinstance(dv, OwnedRef) else None
        inp = ha.try_get("m_DeckNameInput") if isinstance(ha, OwnedRef) else None
        inp_btn = inp.try_get("m_InputButtonCache") if isinstance(inp, OwnedRef) else None
        if not isinstance(inp_btn, OwnedRef):
            return DeckActionResult(
                ok=False, action="rename_deck", message=tr("deck_edit.no_name_input")
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, inp_btn, "DeckNameInput", steps, post_wait=0.25
        )
        if not ok1:
            return DeckActionResult(ok=False, action="rename_deck", message=err1, steps=steps)

        send_custom_input(hwnd, "key", key="CTRL+A", post_wait_ms=80)
        send_custom_input(hwnd, "key", key="BACKSPACE", post_wait_ms=80)
        send_custom_input(hwnd, "type_text", text=new_name, post_wait_ms=120)
        send_custom_input(hwnd, "key", key="ENTER", post_wait_ms=450)
        steps.append(f"rename_type[{new_name}]")

        # Verify m_DeckName updated
        deadline = time.monotonic() + 2.5
        cur_name = ""
        while time.monotonic() < deadline:
            ctx2, _ = self._connect_ctx()
            vc2 = self._find_deck_editor_vc(ctx2) if ctx2 is not None else None
            if vc2 is not None:
                cur_name = str(vc2.try_get("m_DeckName", "") or "")
                if cur_name == new_name:
                    break
            time.sleep(0.15)

        state = self.get_editor_state()
        ok = state.deck_name == new_name
        msg = (
            tr("deck_edit.renamed", deck_name=state.deck_name)
            if ok
            else tr("deck_edit.rename_mismatch", new_name=new_name, deck_name=state.deck_name)
        )
        return DeckActionResult(
            ok=ok,
            action="rename_deck",
            message=msg,
            steps=steps,
            details={"requested_name": new_name, "actual_name": state.deck_name},
            editor_state=state,
        )

    def _act_reset_deck(
        self, hwnd: int, confirm: bool, steps: List[str]
    ) -> DeckActionResult:
        state = self.get_editor_state()
        if not state.in_editor:
            return DeckActionResult(
                ok=False, action="reset_deck", message=state.error or tr("deck_edit.no_editor")
            )
        if not confirm:
            return DeckActionResult(
                ok=True,
                action="reset_deck",
                dry_run=True,
                message=(
                    tr(
                        "deck_edit.reset_preview",
                        deck_name=state.deck_name,
                        main_count=state.main_count,
                        extra_count=state.extra_count,
                    )
                ),
                details={"main_count": state.main_count, "extra_count": state.extra_count},
            )

        if state.main_count == 0 and state.extra_count == 0:
            return DeckActionResult(
                ok=True, action="reset_deck", message=tr("deck_edit.reset_empty"), editor_state=state
            )

        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="reset_deck", message=err)
        vc = self._find_deck_editor_vc(ctx)
        dv = vc.try_get("m_DeckView") if vc is not None else None
        ha = dv.try_get("m_HeaderArea") if isinstance(dv, OwnedRef) else None
        rst_btn = ha.try_get("m_ResetDeckButton") if isinstance(ha, OwnedRef) else None
        if not isinstance(rst_btn, OwnedRef):
            return DeckActionResult(
                ok=False, action="reset_deck", message=tr("deck_edit.no_reset_button")
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, rst_btn, "ResetDeck", steps, post_wait=0.5
        )
        if not ok1:
            return DeckActionResult(ok=False, action="reset_deck", message=err1, steps=steps)

        # Confirm dialog if one appears
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ui = self.actuator.read_ui(include_duel_field=False)
            if ui.dialog_stack and ui.buttons:
                yes_b = next(
                    (
                        b
                        for b in ui.buttons
                        if button_has(b, ("yes", "ok", "clear", "reset", "是", "确定", "清空"))
                        and "cancel" not in b.match_label.lower()
                        and "no" != b.match_label.strip().lower()
                    ),
                    None,
                )
                if yes_b is None and len(ui.buttons) >= 2:
                    yes_b = max(ui.buttons, key=lambda b: b.x)
                if yes_b is not None and yes_b.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, yes_b.btn_ref, f"ConfirmReset({yes_b.label})", steps, post_wait=0.55
                    )
                    continue
            st2 = self.get_editor_state()
            if st2.in_editor and st2.main_count == 0 and st2.extra_count == 0:
                return DeckActionResult(
                    ok=True,
                    action="reset_deck",
                    message=tr("deck_edit.reset_all", deck_name=st2.deck_name),
                    steps=steps,
                    editor_state=st2,
                )
            time.sleep(0.2)

        st_end = self.get_editor_state()
        ok = st_end.main_count == 0 and st_end.extra_count == 0
        return DeckActionResult(
            ok=ok,
            action="reset_deck",
            message=(
                tr("deck_edit.reset_done", deck_name=st_end.deck_name)
                if ok
                else tr("deck_edit.reset_partial", main_count=st_end.main_count, extra_count=st_end.extra_count)
            ),
            steps=steps,
            editor_state=st_end,
        )

    def _act_set_active_deck(
        self, hwnd: int, deck_query: Optional[str], steps: List[str]
    ) -> DeckActionResult:
        if not (deck_query or "").strip():
            return DeckActionResult(
                ok=False, action="set_active_deck", message=tr("deck_edit.active_needs_deck")
            )
        meta, merr = self._resolve_deck_meta(deck_query)
        if meta is None:
            return DeckActionResult(ok=False, action="set_active_deck", message=merr)
        if meta.is_main:
            return DeckActionResult(
                ok=True,
                action="set_active_deck",
                message=tr("deck_edit.active_already", name=meta.name, deck_id=meta.deck_id),
                details={"main_deck_id": meta.deck_id, "name": meta.name},
            )

        # Navigate Home -> DUEL (Colosseum) -> Standard (ColosseumInfo) -> ButtonDeck -> Change Decks
        ui = self.actuator.read_ui(include_duel_field=False)
        if "ColosseumInfoViewController" not in ui.content_stack:
            if "ColosseumViewController" not in ui.content_stack:
                ok_h, err_h = self._navigate_to_home(hwnd, steps)
                if not ok_h:
                    return DeckActionResult(ok=False, action="set_active_deck", message=err_h, steps=steps)
                ui = self.actuator.read_ui(include_duel_field=False)
                duel_btn = next(
                    (
                        b
                        for b in ui.buttons
                        if "DUEL" in [t.strip().upper() for t in b.texts]
                        or b.match_label.strip().upper() == "DUEL"
                        or "决斗" in b.match_label
                    ),
                    None,
                )
                if duel_btn is None or duel_btn.btn_ref is None:
                    return DeckActionResult(
                        ok=False, action="set_active_deck", message=tr("deck_edit.no_duel_button"), steps=steps
                    )
                ok1, err1 = self._click_selection_btn(
                    hwnd, duel_btn.btn_ref, "HomeDuel", steps, post_wait=0.6
                )
                if not ok1:
                    return DeckActionResult(ok=False, action="set_active_deck", message=err1, steps=steps)
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    self._dismiss_common_popups_and_sheets(hwnd, steps)
                    ui = self.actuator.read_ui(include_duel_field=False)
                    if "ColosseumViewController" in ui.content_stack and not ui.dialog_stack and ui.buttons:
                        break
                    time.sleep(0.25)

            self._dismiss_common_popups_and_sheets(hwnd, steps)
            ui = self.actuator.read_ui(include_duel_field=False)
            rank_btn = next(
                (
                    b
                    for b in ui.buttons
                    if "ButtonRankMatch" in b.go_path
                    or "standard" in b.match_label.lower()
                    or "排位" in b.match_label
                    or "标准" in b.match_label
                ),
                None,
            )
            if rank_btn is None or rank_btn.btn_ref is None:
                return DeckActionResult(
                    ok=False, action="set_active_deck", message=tr("deck_edit.no_ranked_button"), steps=steps
                )
            ok2, err2 = self._click_selection_btn(
                hwnd, rank_btn.btn_ref, "ColosseumStandard", steps, post_wait=0.6
            )
            if not ok2:
                return DeckActionResult(ok=False, action="set_active_deck", message=err2, steps=steps)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                self._dismiss_common_popups_and_sheets(hwnd, steps)
                ui = self.actuator.read_ui(include_duel_field=False)
                if "ColosseumInfoViewController" in ui.content_stack and not ui.dialog_stack and ui.buttons:
                    break
                time.sleep(0.25)

        self._dismiss_common_popups_and_sheets(hwnd, steps)
        ui = self.actuator.read_ui(include_duel_field=False)
        deck_slot = next(
            (b for b in ui.buttons if "ButtonDeck" in b.go_path),
            None,
        )
        if deck_slot is None or deck_slot.btn_ref is None:
            return DeckActionResult(
                ok=False, action="set_active_deck", message=tr("deck_edit.no_deck_slot"), steps=steps
            )
        ok3, err3 = self._click_selection_btn(
            hwnd, deck_slot.btn_ref, f"ActiveDeckSlot({deck_slot.label})", steps, post_wait=0.55
        )
        if not ok3:
            return DeckActionResult(ok=False, action="set_active_deck", message=err3, steps=steps)

        # ActionSheet -> Change Decks
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            ui = self.actuator.read_ui(include_duel_field=False)
            if "DeckSelectViewController2" in ui.content_stack:
                break
            if ("ActionSheetViewController" in ui.dialog_stack or "ActionSheet" in ui.top_view) and ui.buttons:
                break
            time.sleep(0.2)

        if "DeckSelectViewController2" not in ui.content_stack:
            chg_btn = next(
                (
                    b
                    for b in ui.buttons
                    if any(k in b.match_label.lower() for k in ("change deck", "更换卡组", "切换卡组", "更换牌组", "切换牌组", "变更牌组", "デッキ変更"))
                ),
                None,
            )
            if chg_btn is None or chg_btn.btn_ref is None:
                avail = ", ".join(b.label for b in ui.buttons)
                return DeckActionResult(
                    ok=False, action="set_active_deck", message=tr("deck_edit.no_change_button", avail=avail), steps=steps
                )
            ok4, err4 = self._click_selection_btn(
                hwnd, chg_btn.btn_ref, f"ChangeDecks({chg_btn.label})", steps, post_wait=0.6
            )
            if not ok4:
                return DeckActionResult(ok=False, action="set_active_deck", message=err4, steps=steps)

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                ui = self.actuator.read_ui(include_duel_field=False)
                if "DeckSelectViewController2" in ui.content_stack and ui.buttons:
                    break
                time.sleep(0.2)

        ok5, err5 = self._find_and_click_deck_in_select(
            hwnd, meta.name, steps, target_id=meta.deck_id
        )
        if not ok5:
            return DeckActionResult(ok=False, action="set_active_deck", message=err5, steps=steps)

        # If clicking opened a deck preview/confirm dialog or action sheet, confirm selection
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            sum_now = self.get_account_summary()
            if sum_now.connected and sum_now.main_deck_id == meta.deck_id:
                # Dismiss trailing "Deck Selected / OK" CommonDialog if shown
                ok_dl = time.monotonic() + 2.5
                while time.monotonic() < ok_dl:
                    ui_ok = self.actuator.read_ui(include_duel_field=False)
                    if ui_ok.dialog_stack and ui_ok.buttons:
                        ok_b = next(
                            (b for b in ui_ok.buttons if button_has(b, ("ok", "yes", "确定", "确认"))),
                            ui_ok.buttons[0],
                        )
                        if ok_b.btn_ref is not None:
                            self._click_selection_btn(
                                hwnd, ok_b.btn_ref, f"DeckSelectedOK({ok_b.label})", steps, post_wait=0.45
                            )
                            continue
                    break
                return DeckActionResult(
                    ok=True,
                    action="set_active_deck",
                    message=tr("deck_edit.active_done", name=meta.name, deck_id=meta.deck_id),
                    steps=steps,
                    details={"main_deck_id": meta.deck_id, "name": meta.name},
                )
            ui_now = self.actuator.read_ui(include_duel_field=False)
            if ui_now.dialog_stack or "DeckBrowserViewController" in ui_now.content_stack:
                sel_btn = next(
                    (
                        b
                        for b in ui_now.buttons
                        if button_has(
                            b, ("yes", "ok", "选择", "使用", "决定"), parts=("select deck", "use this deck", "set deck")
                        )
                        and "cancel" not in b.match_label.lower()
                    ),
                    None,
                )
                if sel_btn is not None and sel_btn.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, sel_btn.btn_ref, f"ConfirmActiveDeck({sel_btn.label})", steps, post_wait=0.6
                    )
                    continue
            time.sleep(0.25)

        sum_end = self.get_account_summary()
        return DeckActionResult(
            ok=(sum_end.connected and sum_end.main_deck_id == meta.deck_id),
            action="set_active_deck",
            message=(
                tr("deck_edit.active_set", name=meta.name, deck_id=meta.deck_id)
                if (sum_end.connected and sum_end.main_deck_id == meta.deck_id)
                else tr("deck_edit.active_mismatch", main_deck_id=sum_end.main_deck_id, deck_id=meta.deck_id)
            ),
            steps=steps,
            details={"expected_deck_id": meta.deck_id, "actual_main_deck_id": sum_end.main_deck_id},
        )

    def _act_sync_deck(
        self,
        hwnd: int,
        cards: Optional[List[Any]],
        ydk: Optional[str],
        allow_unowned: bool,
        confirm: bool,
        steps: List[str],
    ) -> DeckActionResult:
        if not cards and not (ydk and ydk.strip()):
            return DeckActionResult(
                ok=False,
                action="sync_deck",
                message=tr("deck_edit.sync_needs_list"),
            )

        state = self.get_editor_state()
        if not state.in_editor:
            return DeckActionResult(
                ok=False,
                action="sync_deck",
                message=state.error or tr("deck_edit.sync_no_editor"),
            )

        target_main, target_extra, unresolved = self._parse_target_deck_spec(cards, ydk)
        if not target_main and not target_extra:
            return DeckActionResult(
                ok=False,
                action="sync_deck",
                message=tr("deck_edit.sync_unparsed", items=', '.join(unresolved[:10])),
                details={"unresolved": unresolved},
            )

        target_main_list = [cid for cid, cnt in target_main.items() for _ in range(cnt)]
        target_extra_list = [cid for cid, cnt in target_extra.items() for _ in range(cnt)]
        target_audit = self.audit_deck(
            target_main_list, target_extra_list, reg_id=state.regulation_id
        )

        cur_counts: Counter[int] = Counter()
        for e in state.main_cards + state.extra_cards:
            cur_counts[e.cid] += e.count
        tgt_counts: Counter[int] = Counter()
        for cid, cnt in target_main.items():
            tgt_counts[cid] += cnt
        for cid, cnt in target_extra.items():
            tgt_counts[cid] += cnt

        to_remove: Dict[int, int] = {}
        to_add: Dict[int, int] = {}
        for cid in set(cur_counts.keys()) | set(tgt_counts.keys()):
            diff = tgt_counts[cid] - cur_counts[cid]
            if diff < 0:
                to_remove[cid] = -diff
            elif diff > 0:
                to_add[cid] = diff

        rm_total = sum(to_remove.values())
        add_total = sum(to_add.values())
        preview_details = {
            "target_main_count": len(target_main_list),
            "target_extra_count": len(target_extra_list),
            "remove_count": rm_total,
            "add_count": add_total,
            "to_remove": {self.db.name_by_cid(c): n for c, n in sorted(to_remove.items())},
            "to_add": {self.db.name_by_cid(c): n for c, n in sorted(to_add.items())},
            "unresolved": unresolved,
            "target_audit": target_audit.to_dict(),
        }

        if not confirm or unresolved:
            lines = [
                tr(
                    "deck_edit.sync_preview",
                    deck_name=state.deck_name,
                    target_main_list_count=len(target_main_list),
                    target_extra_list_count=len(target_extra_list),
                ),
                tr(
                    "deck_edit.sync_counts",
                    rm_total=rm_total,
                    to_remove_count=len(to_remove),
                    add_total=add_total,
                    to_add_count=len(to_add),
                ),
            ]
            if unresolved:
                lines.append(tr("deck_edit.sync_unknown", unresolved_count=len(unresolved), items=', '.join(unresolved[:10])))
            if not target_audit.is_legal:
                lines.append(tr("deck_edit.sync_audit", issues_count=len(target_audit.issues)) + "; ".join(target_audit.issues[:4]))
            if to_remove:
                rm_s = ", ".join(tr("deck_edit.card_count", name=self.db.name_by_cid(c), count=n) for c, n in list(sorted(to_remove.items()))[:10])
                lines.append(tr("deck_edit.sync_removing", rm_s=rm_s) + (" ..." if len(to_remove) > 10 else ""))
            if to_add:
                add_s = ", ".join(tr("deck_edit.card_count", name=self.db.name_by_cid(c), count=n) for c, n in list(sorted(to_add.items()))[:10])
                lines.append(tr("deck_edit.sync_adding", add_s=add_s) + (" ..." if len(to_add) > 10 else ""))
            lines.append(tr("deck_edit.sync_blocked" if unresolved else "deck_edit.sync_confirm"))
            return DeckActionResult(
                ok=not unresolved,
                action="sync_deck",
                dry_run=True,
                message="\n".join(lines),
                details=preview_details,
            )

        if not to_remove and not to_add:
            return DeckActionResult(
                ok=True,
                action="sync_deck",
                message=tr("deck_edit.sync_same"),
                details=preview_details,
                editor_state=state,
            )

        # Fast path: if removing many cards and keeping very few, reset_deck first then add target
        keep_total = sum(min(cur_counts[c], tgt_counts[c]) for c in cur_counts)
        if rm_total >= 15 and keep_total <= 5:
            rst_res = self._act_reset_deck(hwnd, confirm=True, steps=steps)
            if rst_res.ok:
                to_remove = {}
                to_add = dict(tgt_counts)

        # Ensure unowned visibility matches allow_unowned once before batch adding
        if to_add and allow_unowned:
            self._act_toggle_unowned(hwnd, show_unowned=True, steps=steps)

        rm_ok = 0
        add_ok = 0
        failures: List[str] = []

        for cid, need_rm in sorted(to_remove.items()):
            r = self._act_remove_card(hwnd, str(cid), need_rm, steps)
            got = int(r.details.get("removed", 0))
            rm_ok += got
            if got < need_rm:
                failures.append(tr("deck_edit.sync_remove_failed", card=self.db.name_by_cid(cid), got=got, need_rm=need_rm))

        for cid, need_add in sorted(to_add.items()):
            r = self._act_add_card(
                hwnd, str(cid), need_add, allow_unowned=allow_unowned, steps=steps
            )
            got = int(r.details.get("added", 0))
            add_ok += got
            if got < need_add:
                failures.append(tr("deck_edit.sync_add_failed", card=self.db.name_by_cid(cid), got=got, need_add=need_add))

        post_state = self.get_editor_state()
        ok = len(failures) == 0
        msg = (
            tr(
                "deck_edit.sync_done",
                rm_ok=rm_ok,
                add_ok=add_ok,
                main_count=post_state.main_count,
                extra_count=post_state.extra_count,
            )
            + (tr("deck_edit.sync_legal") if (post_state.audit and post_state.audit.is_legal) else tr("deck_edit.sync_check"))
        )
        if failures:
            msg += tr("deck_edit.sync_failures", items=', '.join(failures[:8]))
        return DeckActionResult(
            ok=ok,
            action="sync_deck",
            message=msg,
            steps=steps,
            details={
                **preview_details,
                "removed_ok": rm_ok,
                "added_ok": add_ok,
                "failures": failures,
            },
            editor_state=post_state,
        )

    def _act_dismantle_excess(
        self, hwnd: int, confirm: bool, steps: List[str]
    ) -> DeckActionResult:
        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="dismantle_excess", message=err)

        s_data = self._get_s_data(ctx)
        _gf, _gp, cp_before = self._read_items_cp_gems(s_data)
        rare_map = self._ensure_card_rare_map(ctx, s_data)
        self._ensure_craft_rates(s_data)
        owned_details = self._read_owned_details(ctx, s_data)

        # Compute excess copies (>3 total) that are dismantleable
        est_cp: Dict[str, int] = {"N": 0, "R": 0, "SR": 0, "UR": 0}
        excess_cards: List[Dict[str, Any]] = []
        total_excess_copies = 0
        for cid, h in owned_details.items():
            total_owned = int(h.get("tn", 0))
            if total_owned <= 3:
                continue
            n_cnt = int(h.get("n", 0))
            g_cnt = int(h.get("p1n", 0))
            r_cnt = int(h.get("p2n", 0))
            dism = n_cnt + g_cnt + r_cnt
            if dism <= 0:
                continue
            to_dism = min(total_owned - 3, dism)
            rar_id = int(h.get("r", 0)) or rare_map.get(cid, 0)
            rar_str = _rarity_label(rar_id) or "N"
            # Game dismantles Normal first, then Glossy, then Royal
            rem = to_dism
            use_n = min(rem, n_cnt); rem -= use_n
            use_g = min(rem, g_cnt); rem -= use_g
            use_r = min(rem, r_cnt)
            gain = (
                use_n * self._dismantle_return_for(rar_id, 1)
                + use_g * self._dismantle_return_for(rar_id, 2)
                + use_r * self._dismantle_return_for(rar_id, 3)
            )
            if rar_str in est_cp:
                est_cp[rar_str] += gain
            total_excess_copies += to_dism
            excess_cards.append(
                {
                    "cid": cid,
                    "name": self.db.name_by_cid(cid),
                    "rarity": rar_str,
                    "owned": total_owned,
                    "excess": to_dism,
                    "est_cp": gain,
                }
            )

        excess_cards.sort(key=lambda x: (-RARITY_NAME_TO_ID.get(x["rarity"], 0), -x["excess"], x["cid"]))
        preview = {
            "excess_unique_cards": len(excess_cards),
            "total_excess_copies": total_excess_copies,
            "estimated_cp_gain": est_cp,
            "current_cp": cp_before,
            "sample": excess_cards[:15],
        }
        cp_s = ", ".join(f"{k}=+{v}" for k, v in est_cp.items() if v > 0) or tr("deck_edit.none")
        if not confirm:
            return DeckActionResult(
                ok=True,
                action="dismantle_excess",
                dry_run=True,
                message=(
                    tr(
                        "deck_edit.excess_preview",
                        excess_cards_count=len(excess_cards),
                        total_excess_copies=total_excess_copies,
                        cp_s=cp_s,
                    )
                ),
                details=preview,
            )

        if total_excess_copies == 0:
            return DeckActionResult(
                ok=True,
                action="dismantle_excess",
                message=tr("deck_edit.excess_none"),
                details=preview,
            )

        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(
                ok=False,
                action="dismantle_excess",
                message=tr("deck_edit.excess_no_editor"),
            )
        menu_btn = vc.try_get("m_MenuButton")
        if not isinstance(menu_btn, OwnedRef):
            return DeckActionResult(
                ok=False, action="dismantle_excess", message=tr("deck_edit.no_menu_button")
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, menu_btn, "DeckMenuButton", steps, post_wait=0.55
        )
        if not ok1:
            return DeckActionResult(ok=False, action="dismantle_excess", message=err1, steps=steps)

        # Wait for DeckEditSubMenuViewController
        deadline = time.monotonic() + 6.0
        ui = self.actuator.read_ui(include_duel_field=False)
        while time.monotonic() < deadline:
            ui = self.actuator.read_ui(include_duel_field=False)
            if "DeckEditSubMenuViewController" in ui.content_stack and ui.buttons:
                break
            time.sleep(0.2)

        extra_btn = next(
            (
                b
                for b in ui.buttons
                if any(
                    k in b.match_label.lower()
                    for k in ("dismantle all extra", "多余", "余剰", "extra cards")
                )
            ),
            None,
        )
        if extra_btn is None or extra_btn.btn_ref is None:
            return DeckActionResult(
                ok=False,
                action="dismantle_excess",
                message=tr("deck_edit.no_excess_button"),
                steps=steps,
            )
        ok2, err2 = self._click_selection_btn(
            hwnd, extra_btn.btn_ref, f"DismantleExtra({extra_btn.label})", steps, post_wait=0.6
        )
        if not ok2:
            return DeckActionResult(ok=False, action="dismantle_excess", message=err2, steps=steps)

        # Confirm dismantle dialogs and close result dialog
        deadline2 = time.monotonic() + 12.0
        confirmed = False
        while time.monotonic() < deadline2:
            ui_now = self.actuator.read_ui(include_duel_field=False)
            if not ui_now.dialog_stack and "DeckEditSubMenuViewController" not in ui_now.content_stack and confirmed:
                break
            if ui_now.dialog_stack and ui_now.buttons:
                conf_b = next(
                    (
                        b
                        for b in ui_now.buttons
                        if button_has(b, ("yes", "ok", "close", "分解", "确定", "确认", "关闭"), parts=("dismantle",))
                        and "cancel" not in b.match_label.lower()
                        and "no" != b.match_label.strip().lower()
                    ),
                    None,
                )
                if conf_b is None and len(ui_now.buttons) == 1:
                    conf_b = ui_now.buttons[0]
                elif conf_b is None and len(ui_now.buttons) >= 2:
                    conf_b = max(ui_now.buttons, key=lambda b: b.x)
                if conf_b is not None and conf_b.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, conf_b.btn_ref, f"ExtraConfirm({conf_b.label})", steps, strict_hover=False, post_wait=0.8
                    )
                    confirmed = True
                    continue
            time.sleep(0.25)

        state = self.get_editor_state()
        return DeckActionResult(
            ok=True,
            action="dismantle_excess",
            message=(
                tr(
                    "deck_edit.excess_done",
                    total_excess_copies=total_excess_copies,
                    ur=state.cp.get('UR',0),
                    sr=state.cp.get('SR',0),
                    r=state.cp.get('R',0),
                    n=state.cp.get('N',0),
                )
            ),
            steps=steps,
            details={**preview, "after_cp": state.cp},
            editor_state=state,
        )

    def _act_search(
        self, hwnd: int, query: str, steps: List[str]
    ) -> DeckActionResult:
        if not query.strip():
            return DeckActionResult(ok=False, action="search", message=tr("deck_edit.search_needs_query"))

        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="search", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="search", message=tr("deck_edit.no_editor"))

        s_data = self._get_s_data(ctx)
        game_lang = self._read_game_lang(s_data)
        search_text, resolved = self._choose_search_text(query, game_lang)

        cv = vc.try_get("m_CollectionView")
        fsa = cv.try_get("m_FilterAndSearchArea") if isinstance(cv, OwnedRef) else None
        inp = fsa.try_get("m_InputField") if isinstance(fsa, OwnedRef) else None
        inp_btn = inp.try_get("m_InputButtonCache") if isinstance(inp, OwnedRef) else None
        if not isinstance(inp_btn, OwnedRef):
            return DeckActionResult(
                ok=False, action="search", message=tr("deck_edit.no_search_input")
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, inp_btn, "SearchInput", steps, post_wait=0.2
        )
        if not ok1:
            return DeckActionResult(ok=False, action="search", message=err1, steps=steps)

        send_custom_input(hwnd, "key", key="CTRL+A", post_wait_ms=80)
        send_custom_input(hwnd, "key", key="BACKSPACE", post_wait_ms=80)
        send_custom_input(hwnd, "type_text", text=search_text, post_wait_ms=100)
        send_custom_input(hwnd, "key", key="ENTER", post_wait_ms=650)
        steps.append(f"search_type[{search_text}]")

        state = self.get_editor_state()
        msg = tr("deck_edit.searched", search_text=search_text, visible_collection_count=len(state.visible_collection))
        if resolved and search_text != query.strip():
            msg = tr(
                "deck_edit.searched_as",
                query=query.strip(),
                search_text=search_text,
                visible_collection_count=len(state.visible_collection),
            )
        return DeckActionResult(
            ok=True,
            action="search",
            message=msg,
            steps=steps,
            details={
                "raw_query": query,
                "search_text": search_text,
                "visible_count": len(state.visible_collection),
            },
            editor_state=state,
        )

    def _act_clear_search(self, hwnd: int, steps: List[str]) -> DeckActionResult:
        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="clear_search", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="clear_search", message=tr("deck_edit.no_editor"))

        cv = vc.try_get("m_CollectionView")
        fsa = cv.try_get("m_FilterAndSearchArea") if isinstance(cv, OwnedRef) else None
        clear_btn = fsa.try_get("m_ClearButton") if isinstance(fsa, OwnedRef) else None
        if not isinstance(clear_btn, OwnedRef):
            return DeckActionResult(
                ok=False, action="clear_search", message=tr("deck_edit.no_clear_button")
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, clear_btn, "ClearSearch", steps, post_wait=0.55
        )
        if not ok1:
            return DeckActionResult(ok=False, action="clear_search", message=err1, steps=steps)

        state = self.get_editor_state()
        return DeckActionResult(
            ok=True,
            action="clear_search",
            message=tr("deck_edit.search_cleared"),
            steps=steps,
            editor_state=state,
        )

    def _act_toggle_unowned(
        self, hwnd: int, show_unowned: Optional[bool], steps: List[str]
    ) -> DeckActionResult:
        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="toggle_unowned", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="toggle_unowned", message=tr("deck_edit.no_editor"))

        cur_state = self._read_show_unowned(ctx, vc)
        if show_unowned is not None and cur_state is not None and cur_state == show_unowned:
            return DeckActionResult(
                ok=True,
                action="toggle_unowned",
                message=tr("deck_edit.unowned_already", show_unowned=tr('common.on') if show_unowned else tr('common.off')),
                steps=steps,
                details={"show_unowned": cur_state},
                editor_state=self.get_editor_state(),
            )

        cv = vc.try_get("m_CollectionView")
        fsa = cv.try_get("m_FilterAndSearchArea") if isinstance(cv, OwnedRef) else None
        btn = fsa.try_get("m_NotOwnButton") if isinstance(fsa, OwnedRef) else None
        if not isinstance(btn, OwnedRef):
            return DeckActionResult(
                ok=False, action="toggle_unowned", message=tr("deck_edit.no_unowned_button")
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, btn, "NotOwnToggle", steps, post_wait=0.5
        )
        if not ok1:
            return DeckActionResult(ok=False, action="toggle_unowned", message=err1, steps=steps)

        state = self.get_editor_state()
        return DeckActionResult(
            ok=True,
            action="toggle_unowned",
            message=tr("deck_edit.unowned_switched", show_unowned=tr('common.on') if state.show_unowned else tr('common.off')),
            steps=steps,
            details={"show_unowned": state.show_unowned},
            editor_state=state,
        )

    def _act_add_card(
        self,
        hwnd: int,
        card: str,
        count: int,
        allow_unowned: bool,
        steps: List[str],
    ) -> DeckActionResult:
        if not card.strip():
            return DeckActionResult(ok=False, action="add_card", message=tr("deck_edit.add_needs_card"))

        resolved = self.resolve_card(card)
        if resolved is None:
            return DeckActionResult(
                ok=False, action="add_card", message=tr("deck_edit.card_unresolved_check", card=card)
            )
        cid, cn_name, game_name = resolved

        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="add_card", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="add_card", message=tr("deck_edit.no_editor"))

        # Check if already visible in collection grid
        btn = self._find_collection_card_button(ctx, vc, cid)
        if btn is None:
            if allow_unowned:
                self._act_toggle_unowned(hwnd, show_unowned=True, steps=steps)
            search_kw = game_name or cn_name
            sr = self._act_search(hwnd, query=search_kw, steps=steps)
            if not sr.ok:
                return DeckActionResult(
                    ok=False, action="add_card", message=tr("deck_edit.add_search_failed", message=sr.message), steps=steps
                )

        added = 0
        for _ in range(count):
            ctx, err = self._connect_ctx()
            if ctx is None:
                break
            vc = self._find_deck_editor_vc(ctx)
            if vc is None:
                break
            before_cnt = self._count_cid_in_live_deck(cid)
            ctx, _ = self._connect_ctx()
            assert ctx is not None
            vc = self._find_deck_editor_vc(ctx)
            if vc is None:
                break
            btn = self._find_collection_card_button(ctx, vc, cid)
            if btn is None:
                return DeckActionResult(
                    ok=added > 0,
                    action="add_card",
                    message=(
                        tr("deck_edit.add_not_visible", cn_name=cn_name, cid=cid, game_name=game_name)
                        + (tr("deck_edit.add_so_far", added=added) if added else "")
                    ),
                    steps=steps,
                    details={"cid": cid, "added": added},
                    editor_state=self.get_editor_state(),
                )

            ok_rc, _err_rc = self._click_selection_btn(
                hwnd, btn, f"AddCard({cn_name})", steps, right_click=True, post_wait=0.35
            )
            after_cnt = self._count_cid_in_live_deck(cid)
            if ok_rc and after_cnt > before_cnt:
                added += 1
                continue

            # Fallback: left-click to select in DetailView -> click m_AddCardButton
            ok_lc, err_lc = self._click_selection_btn(
                hwnd, btn, f"SelectForAdd({cn_name})", steps, right_click=False, post_wait=0.3
            )
            if ok_lc:
                ctx2, _ = self._connect_ctx()
                vc2 = self._find_deck_editor_vc(ctx2) if ctx2 is not None else None
                det = vc2.try_get("m_DetailView") if vc2 is not None else None
                ma = det.try_get("m_MenuArea") if isinstance(det, OwnedRef) else None
                add_btn = ma.try_get("m_AddCardButton") if isinstance(ma, OwnedRef) else None
                if isinstance(add_btn, OwnedRef) and ctx2 is not None and _button_interactable(ctx2, add_btn):
                    self._click_selection_btn(
                        hwnd, add_btn, f"DetailAdd({cn_name})", steps, post_wait=0.35
                    )
                    after_cnt2 = self._count_cid_in_live_deck(cid)
                    if after_cnt2 > before_cnt:
                        added += 1
                        continue
            # Count did not increase (hit banlist/3-copy/deck-max limit)
            break

        state = self.get_editor_state()
        ok = added == count
        msg = (
            tr("deck_edit.added", added=added, cn_name=cn_name, cid=cid)
            if added > 0
            else tr("deck_edit.add_failed", cn_name=cn_name, cid=cid)
        )
        if 0 < added < count:
            msg += tr("deck_edit.add_partial", count=count, added=added)
        return DeckActionResult(
            ok=ok,
            action="add_card",
            message=msg,
            steps=steps,
            details={"cid": cid, "cn_name": cn_name, "requested": count, "added": added},
            editor_state=state,
        )

    def _act_remove_card(
        self, hwnd: int, card: str, count: int, steps: List[str]
    ) -> DeckActionResult:
        if not card.strip():
            return DeckActionResult(ok=False, action="remove_card", message=tr("deck_edit.remove_needs_card"))

        resolved = self.resolve_card(card)
        if resolved is None:
            return DeckActionResult(
                ok=False, action="remove_card", message=tr("deck_edit.card_unresolved", card=card)
            )
        cid, cn_name, _game_name = resolved

        removed = 0
        for _ in range(count):
            ctx, err = self._connect_ctx()
            if ctx is None:
                return DeckActionResult(ok=removed > 0, action="remove_card", message=err, steps=steps)
            vc = self._find_deck_editor_vc(ctx)
            if vc is None:
                return DeckActionResult(
                    ok=False, action="remove_card", message=tr("deck_edit.no_editor"), steps=steps
                )

            m_ids, e_ids = self._read_live_deck_cids(vc)
            before_cnt = m_ids.count(cid) + e_ids.count(cid)
            if before_cnt <= 0:
                break

            btn = self._find_deck_card_button(vc, cid)
            if btn is None:
                return DeckActionResult(
                    ok=removed > 0,
                    action="remove_card",
                    message=tr("deck_edit.remove_not_visible", cn_name=cn_name, cid=cid),
                    steps=steps,
                    details={"cid": cid, "removed": removed},
                    editor_state=self.get_editor_state(),
                )

            ok_rc, _err_rc = self._click_selection_btn(
                hwnd, btn, f"RemoveCard({cn_name})", steps, right_click=True, post_wait=0.35
            )
            after_cnt = self._count_cid_in_live_deck(cid)
            if ok_rc and after_cnt < before_cnt:
                removed += 1
                continue

            # Fallback: left-click to select in DetailView -> click m_RemoveCardButton
            ok_lc, _err_lc = self._click_selection_btn(
                hwnd, btn, f"SelectForRemove({cn_name})", steps, right_click=False, post_wait=0.3
            )
            if ok_lc:
                ctx2, _ = self._connect_ctx()
                vc2 = self._find_deck_editor_vc(ctx2) if ctx2 is not None else None
                det = vc2.try_get("m_DetailView") if vc2 is not None else None
                ma = det.try_get("m_MenuArea") if isinstance(det, OwnedRef) else None
                rem_btn = ma.try_get("m_RemoveCardButton") if isinstance(ma, OwnedRef) else None
                if isinstance(rem_btn, OwnedRef) and ctx2 is not None and _button_interactable(ctx2, rem_btn):
                    self._click_selection_btn(
                        hwnd, rem_btn, f"DetailRemove({cn_name})", steps, post_wait=0.35
                    )
                    after_cnt2 = self._count_cid_in_live_deck(cid)
                    if after_cnt2 < before_cnt:
                        removed += 1
                        continue
            break

        state = self.get_editor_state()
        ok = removed > 0
        msg = (
            tr("deck_edit.removed", removed=removed, cn_name=cn_name, cid=cid)
            if removed > 0
            else tr("deck_edit.remove_failed", cn_name=cn_name, cid=cid)
        )
        return DeckActionResult(
            ok=ok,
            action="remove_card",
            message=msg,
            steps=steps,
            details={"cid": cid, "cn_name": cn_name, "requested": count, "removed": removed},
            editor_state=state,
        )

    def _act_clear_illegal(self, hwnd: int, steps: List[str]) -> DeckActionResult:
        state = self.get_editor_state()
        if not state.in_editor or state.audit is None:
            return DeckActionResult(
                ok=False,
                action="clear_illegal",
                message=state.error or tr("deck_edit.no_editor"),
                editor_state=state,
            )

        if not state.audit.illegal_cids:
            return DeckActionResult(
                ok=True,
                action="clear_illegal",
                message=tr("deck_edit.clean_nothing"),
                details={"removed": []},
                editor_state=state,
            )

        removed_log: List[Dict[str, Any]] = []
        failed_log: List[Dict[str, Any]] = []
        for cid, need_rm in sorted(state.audit.illegal_cids.items()):
            res = self._act_remove_card(hwnd, str(cid), need_rm, steps)
            got = int(res.details.get("removed", 0))
            cn_name = self.db.name_by_cid(cid)
            if got > 0:
                removed_log.append({"cid": cid, "name": cn_name, "removed": got, "requested": need_rm})
            if got < need_rm:
                failed_log.append({"cid": cid, "name": cn_name, "removed": got, "requested": need_rm})

        post_state = self.get_editor_state()
        summary_parts = [tr("deck_edit.card_count", name=r["name"], count=r["removed"]) for r in removed_log]
        msg = tr("deck_edit.clean_done", items=', '.join(summary_parts) if summary_parts else tr('deck_edit.none'))
        if failed_log:
            fail_parts = [tr("deck_edit.clean_missing", name=f['name'], requested=f['requested']-f['removed']) for f in failed_log]
            msg += tr("deck_edit.clean_failures", items=', '.join(fail_parts))
        if post_state.audit:
            msg += (
                tr("deck_edit.clean_counts", main_count=post_state.main_count, extra_count=post_state.extra_count)
                + (tr("deck_edit.clean_legal") if post_state.audit.is_legal else tr(
                    "deck_edit.clean_issues",
                    issues_count=len(post_state.audit.issues),
                ))
            )
        return DeckActionResult(
            ok=len(failed_log) == 0,
            action="clear_illegal",
            message=msg,
            steps=steps,
            details={"removed": removed_log, "failed": failed_log},
            editor_state=post_state,
        )

    def _act_select_card(
        self, hwnd: int, card: str, steps: List[str]
    ) -> DeckActionResult:
        if not card.strip():
            return DeckActionResult(ok=False, action="select_card", message=tr("deck_edit.select_needs_card"))

        resolved = self.resolve_card(card)
        if resolved is None:
            return DeckActionResult(
                ok=False, action="select_card", message=tr("deck_edit.card_unresolved", card=card)
            )
        cid, cn_name, game_name = resolved

        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="select_card", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="select_card", message=tr("deck_edit.no_editor"))

        # 1. Try deck view first, then currently visible collection grid
        btn = self._find_deck_card_button(vc, cid) or self._find_collection_card_button(ctx, vc, cid)
        if btn is None:
            self._act_toggle_unowned(hwnd, show_unowned=True, steps=steps)
            sr = self._act_search(hwnd, query=game_name or cn_name, steps=steps)
            if not sr.ok:
                return DeckActionResult(ok=False, action="select_card", message=sr.message, steps=steps)
            ctx, _ = self._connect_ctx()
            assert ctx is not None
            vc = self._find_deck_editor_vc(ctx)
            if vc is not None:
                btn = self._find_collection_card_button(ctx, vc, cid)

        if btn is None:
            return DeckActionResult(
                ok=False,
                action="select_card",
                message=tr("deck_edit.select_not_found", cn_name=cn_name, cid=cid),
                steps=steps,
                editor_state=self.get_editor_state(),
            )

        ok1, err1 = self._click_selection_btn(
            hwnd, btn, f"SelectCard({cn_name})", steps, right_click=False, post_wait=0.35
        )
        if not ok1:
            return DeckActionResult(ok=False, action="select_card", message=err1, steps=steps)

        # Wait briefly until DetailView reflects cid
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            ctx2, _ = self._connect_ctx()
            vc2 = self._find_deck_editor_vc(ctx2) if ctx2 is not None else None
            det = vc2.try_get("m_DetailView") if vc2 is not None else None
            if isinstance(det, OwnedRef) and det.try_get("m_CardID") == cid:
                break
            time.sleep(0.1)

        state = self.get_editor_state()
        sel = state.selected_card
        ok = sel is not None and sel.cid == cid
        msg = (
            tr(
                "deck_edit.selected",
                cn_name=cn_name,
                cid=cid,
                rarity=sel.rarity,
                owned=sel.owned,
                can_craft=sel.can_craft,
                can_dismantle=sel.can_dismantle,
            )
            if sel
            else tr("deck_edit.select_not_loaded", cn_name=cn_name, cid=cid)
        )
        return DeckActionResult(
            ok=ok,
            action="select_card",
            message=msg,
            steps=steps,
            details={"selected": sel.to_dict() if sel else None},
            editor_state=state,
        )

    def _snapshot_card_craft_state(
        self, cid: int, rar_id_hint: int = 0
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        """Read fresh owned finish breakdown & CP balances for cid from ClientWork.s_data."""
        ctx, err = self._connect_ctx()
        if ctx is None:
            return None, err
        s_data = self._get_s_data(ctx)
        _gf, _gp, cp = self._read_items_cp_gems(s_data)
        rare_map = self._ensure_card_rare_map(ctx, s_data)
        self._ensure_craft_rates(s_data)
        owned_details = self._read_owned_details(ctx, s_data)

        h = owned_details.get(cid)
        basic = int(h.get("n", 0)) if h else 0
        glossy = int(h.get("p1n", 0)) if h else 0
        royal = int(h.get("p2n", 0)) if h else 0
        locked = (
            (int(h.get("p_n", 0)) + int(h.get("p_p1n", 0)) + int(h.get("p_p2n", 0)))
            if h
            else 0
        )
        total = int(h.get("tn", 0)) if h else 0
        dismantleable = basic + glossy + royal
        rar_id = int(h.get("r", 0)) if (h and h.get("r")) else (rare_map.get(cid, 0) or rar_id_hint)
        rar_str = _rarity_label(rar_id) or "?"
        return (
            {
                "owned": {
                    "basic": basic,
                    "glossy": glossy,
                    "royal": royal,
                    "locked": locked,
                    "dismantleable": dismantleable,
                    "total": total,
                },
                "cp": dict(cp),
                "rarity_id": rar_id,
                "rarity": rar_str,
                "rarity_cp": int(cp.get(rar_str, 0)),
            },
            "",
        )

    @staticmethod
    def _format_owned_breakdown(od: Dict[str, int]) -> str:
        parts = [
            tr("crafting.owned_basic", basic=od.get('basic', 0)),
            tr("crafting.owned_glossy", glossy=od.get('glossy', 0)),
            tr("crafting.owned_royal", royal=od.get('royal', 0)),
        ]
        if od.get("locked", 0):
            parts.append(tr("crafting.owned_locked", locked=od.get('locked', 0)))
        return tr("crafting.owned_total", total=od.get('total', 0), items='/'.join(parts))

    def _find_top_dialog_vc(
        self, ctx: OwnedContext, class_substr: str = ""
    ) -> Optional[OwnedRef]:
        """Locate the topmost ViewController on DialogViewControllerManager.viewStack."""
        try:
            dvcm = ctx.get_class("YgomGame.Menu.DialogViewControllerManager").try_get("Instance")
            if not isinstance(dvcm, OwnedRef):
                return None
            vs = dvcm.try_get("viewStack")
            if not isinstance(vs, OwnedRef):
                return None
            for vc in reversed(vs.as_list(25)):
                if not isinstance(vc, OwnedRef):
                    continue
                if not class_substr or class_substr in vc.class_name():
                    return vc
        except Exception:
            return None
        return None

    def _inspect_card_craft_dialog(self, ctx: OwnedContext) -> Optional[Dict[str, Any]]:
        """Inspect live YgomGame.Deck.CardCraftDialog & CraftGroup fields via IL2CPP."""
        vc = self._find_top_dialog_vc(ctx, "CardCraftDialog")
        if vc is None:
            return None
        card_id = vc.try_any("<m_CurrentCardID>k__BackingField", "m_CurrentCardID")
        cur_prem = vc.try_any("<m_CurrentPremium>k__BackingField", "m_CurrentPremium")
        target_prem = vc.try_get("targetPrem")
        craft_num = vc.try_get("craftNum")
        mode = vc.try_get("mode")
        craft_btn = vc.try_get("m_CraftButton")
        destructive_btn = vc.try_get("m_DestructiveButton")
        cancel_btn = vc.try_get("m_CancelButton")

        cg = vc.try_get("m_CraftGroup")
        inc_btn = None
        dec_btn = None
        target_btn = None
        exchange_btn = None
        prem_text = ""
        if isinstance(cg, OwnedRef):
            inc_btn = cg.try_any("<m_IncrementButton>k__BackingField", "m_IncrementButton")
            dec_btn = cg.try_any("<m_DecrementButton>k__BackingField", "m_DecrementButton")
            target_btn = cg.try_any("m_TargetButton", "<m_TargetButton>k__BackingField")
            exchange_btn = cg.try_any("<m_ExchangeButton>k__BackingField", "m_ExchangeButton")
            pt_ref = cg.try_any("<m_TextPremiumNum>k__BackingField", "m_TextPremiumNum")
            if isinstance(pt_ref, OwnedRef):
                pt = pt_ref.try_any("m_text", "text", default="")
                if isinstance(pt, str):
                    prem_text = pt.strip()

        eff_prem = cur_prem if isinstance(cur_prem, int) and cur_prem in (1, 2, 3) else (
            target_prem if isinstance(target_prem, int) and target_prem in (1, 2, 3) else None
        )
        return {
            "vc": vc,
            "card_id": int(card_id) if isinstance(card_id, int) else None,
            "premium": eff_prem,
            "raw_current_premium": cur_prem if isinstance(cur_prem, int) else None,
            "raw_target_premium": target_prem if isinstance(target_prem, int) else None,
            "craft_num": int(craft_num) if isinstance(craft_num, int) else None,
            "mode": int(mode) if isinstance(mode, int) else None,
            "craft_btn": craft_btn if isinstance(craft_btn, OwnedRef) else None,
            "destructive_btn": destructive_btn if isinstance(destructive_btn, OwnedRef) else None,
            "cancel_btn": cancel_btn if isinstance(cancel_btn, OwnedRef) else None,
            "inc_btn": inc_btn if isinstance(inc_btn, OwnedRef) else None,
            "dec_btn": dec_btn if isinstance(dec_btn, OwnedRef) else None,
            "target_btn": target_btn if isinstance(target_btn, OwnedRef) else None,
            "exchange_btn": exchange_btn if isinstance(exchange_btn, OwnedRef) else None,
            "prem_text": prem_text,
        }

    def _set_craft_quantity(self, hwnd: int, cid: int, count: int, steps: List[str]) -> bool:
        for _ in range(count + 3):
            ctx, _err = self._connect_ctx()
            info = self._inspect_card_craft_dialog(ctx) if ctx is not None else None
            if info is None or info["card_id"] != cid or info["craft_num"] is None:
                return False
            if info["craft_num"] == count:
                return True
            btn = info["inc_btn"] if info["craft_num"] < count else info["dec_btn"]
            if btn is None or not self._click_selection_btn(hwnd, btn, "CraftQty", steps, post_wait=0.12)[0]:
                return False
        return False

    def _cancel_craft_dialog(self, hwnd: int, steps: List[str]) -> None:
        """Best-effort safe cancel of an open CardCraftDialog."""
        ctx, _ = self._connect_ctx()
        if ctx is not None:
            info = self._inspect_card_craft_dialog(ctx)
            if info and isinstance(info.get("cancel_btn"), OwnedRef):
                cbtn = info["cancel_btn"]
                if _button_interactable(ctx, cbtn) and _vp_center(cbtn) is not None:
                    self._click_selection_btn(
                        hwnd, cbtn, "CancelCraftDialog", steps, strict_hover=False, post_wait=0.45
                    )
                    return
        ui = self.actuator.read_ui(include_duel_field=False)
        cancel_b = next(
            (
                b
                for b in ui.buttons
                if any(k in b.match_label.lower() or k in b.go_path.lower() for k in ("cancel", "取消", "close", "关闭"))
                and b.btn_ref is not None
            ),
            None,
        )
        if cancel_b is not None and cancel_b.btn_ref is not None:
            self._click_selection_btn(
                hwnd, cancel_b.btn_ref, f"CancelCraftDialog({cancel_b.label})", steps, strict_hover=False, post_wait=0.45
            )
        else:
            send_custom_input(hwnd, "key", key="ESC", post_wait_ms=400)
            steps.append("key[ESC_cancel_craft]")

    def _ensure_safe_dismantle_dialog_state(
        self,
        hwnd: int,
        cid: int,
        iter_owned: Dict[str, int],
        allow_royal: bool,
        steps: List[str],
        dlg_ui: Any,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Verify & normalize CardCraftDialog finish selection and +/- quantity before dismantling.

        Priority: Basic (1) -> Glossy (2) -> Royal (3, ONLY if allow_royal=True).
        Aborts & cancels the dialog rather than risking unintended Royal/Glossy dismantle.
        """
        basic = iter_owned.get("basic", 0)
        glossy = iter_owned.get("glossy", 0)
        royal = iter_owned.get("royal", 0)
        present_finishes = [fid for fid, cnt in ((1, basic), (2, glossy), (3, royal)) if cnt > 0]
        multi_finish = len(present_finishes) > 1

        if basic > 0:
            desired_prem = 1
        elif glossy > 0:
            desired_prem = 2
        elif royal > 0 and allow_royal:
            desired_prem = 3
        else:
            self._cancel_craft_dialog(hwnd, steps)
            return (
                False,
                tr("crafting.block_no_finish", basic=basic, glossy=glossy, royal=royal, allow_royal=allow_royal),
                {"multi_finish": multi_finish, "allow_royal": allow_royal},
            )

        safety_log: Dict[str, Any] = {
            "multi_finish": multi_finish,
            "present_finishes": [FINISH_ID_TO_NAME[f] for f in present_finishes],
            "desired_finish": FINISH_ID_TO_NAME[desired_prem],
            "allow_royal": allow_royal,
            "finish_switches": 0,
            "quantity_adjustments": 0,
            "dialog_buttons": [f"{b.label}({b.go_path})" for b in dlg_ui.buttons[:12]],
        }

        ctx, _ = self._connect_ctx()
        info = self._inspect_card_craft_dialog(ctx) if ctx is not None else None
        if info is None:
            # Cannot read CardCraftDialog internals; refuse if multi-finish includes royal and not allow_royal
            if royal > 0 and not allow_royal:
                self._cancel_craft_dialog(hwnd, steps)
                return (
                    False,
                    tr("crafting.block_royal_unreadable"),
                    safety_log,
                )
            safety_log["inspection"] = "fallback_ui_only"
            return True, "", safety_log

        safety_log["dialog_card_id"] = info.get("card_id")
        safety_log["observed_finish_before"] = FINISH_ID_TO_NAME.get(info.get("premium") or 0, str(info.get("premium")))
        safety_log["craft_num_before"] = info.get("craft_num")
        safety_log["prem_text"] = info.get("prem_text", "")

        if info.get("card_id") is not None and info["card_id"] != cid:
            self._cancel_craft_dialog(hwnd, steps)
            return (
                False,
                tr("crafting.block_wrong_card", card_id=info['card_id'], cid=cid),
                safety_log,
            )

        # 1. Switch target finish if dialog is not pointing at our preferred safe finish
        cur_prem = info.get("premium")
        if cur_prem is not None and cur_prem != desired_prem:
            for _attempt in range(4):
                ctx2, _ = self._connect_ctx()
                info2 = self._inspect_card_craft_dialog(ctx2) if ctx2 is not None else None
                if info2 is None:
                    break
                cur_prem = info2.get("premium")
                if cur_prem == desired_prem:
                    break
                switch_btn = info2.get("target_btn") or info2.get("exchange_btn")
                if (
                    ctx2 is not None
                    and isinstance(switch_btn, OwnedRef)
                    and _button_interactable(ctx2, switch_btn)
                    and _vp_center(switch_btn) is not None
                ):
                    ok_sw, _ = self._click_selection_btn(
                        hwnd,
                        switch_btn,
                        f"SwitchFinish(cur={FINISH_LABELS.get(cur_prem or 0, cur_prem)}->want={FINISH_LABELS[desired_prem]})",
                        steps,
                        strict_hover=False,
                        post_wait=0.3,
                    )
                    if ok_sw:
                        safety_log["finish_switches"] += 1
                        continue
                break

        # Re-read dialog state after any finish switch
        ctx3, _ = self._connect_ctx()
        info3 = self._inspect_card_craft_dialog(ctx3) if ctx3 is not None else info
        cur_prem = info3.get("premium") if info3 else None
        safety_log["observed_finish_after"] = FINISH_ID_TO_NAME.get(cur_prem or 0, str(cur_prem))

        # Hard safety checks against accidental Royal / higher-finish dismantle
        if not allow_royal and cur_prem == 3:
            self._cancel_craft_dialog(hwnd, steps)
            return (
                False,
                tr("crafting.block_royal_selected"),
                safety_log,
            )
        if desired_prem == 1 and cur_prem in (2, 3):
            self._cancel_craft_dialog(hwnd, steps)
            return (
                False,
                tr("crafting.block_basic_first", basic=basic, cur_prem=FINISH_LABELS.get(cur_prem, cur_prem)),
                safety_log,
            )
        if multi_finish and cur_prem is None and royal > 0 and not allow_royal:
            self._cancel_craft_dialog(hwnd, steps)
            return (
                False,
                tr("crafting.block_finish_unknown"),
                safety_log,
            )

        # Secondary text guard when premium field is unavailable
        if cur_prem is None and royal > 0 and not allow_royal:
            joined_txt = " ".join(dlg_ui.dialog_texts).lower()
            if any(k in joined_txt for k in ("royal finish", "钻碎", "ロイヤル")):
                self._cancel_craft_dialog(hwnd, steps)
                return (
                    False,
                    tr("crafting.block_royal_text"),
                    safety_log,
                )

        # 2. Ensure craftNum == 1 for single-copy verified dismantle iteration
        craft_num = info3.get("craft_num") if info3 else None
        if isinstance(craft_num, int) and craft_num != 1:
            if craft_num > 1:
                for _ in range(min(craft_num - 1, 10)):
                    ctx_q, _ = self._connect_ctx()
                    info_q = self._inspect_card_craft_dialog(ctx_q) if ctx_q is not None else None
                    if info_q is None:
                        break
                    cn_now = info_q.get("craft_num")
                    if not isinstance(cn_now, int) or cn_now <= 1:
                        craft_num = cn_now
                        break
                    dec_btn = info_q.get("dec_btn")
                    if (
                        ctx_q is not None
                        and isinstance(dec_btn, OwnedRef)
                        and _button_interactable(ctx_q, dec_btn)
                        and _vp_center(dec_btn) is not None
                    ):
                        ok_d, _ = self._click_selection_btn(
                            hwnd, dec_btn, "DismantleQty(-)", steps, strict_hover=False, post_wait=0.22
                        )
                        if ok_d:
                            safety_log["quantity_adjustments"] -= 1
                            continue
                    break
            elif craft_num == 0:
                ctx_q, _ = self._connect_ctx()
                info_q = self._inspect_card_craft_dialog(ctx_q) if ctx_q is not None else None
                inc_btn = info_q.get("inc_btn") if info_q else None
                if (
                    ctx_q is not None
                    and isinstance(inc_btn, OwnedRef)
                    and _button_interactable(ctx_q, inc_btn)
                    and _vp_center(inc_btn) is not None
                ):
                    ok_i, _ = self._click_selection_btn(
                        hwnd, inc_btn, "DismantleQty(+)", steps, strict_hover=False, post_wait=0.22
                    )
                    if ok_i:
                        safety_log["quantity_adjustments"] += 1

            ctx_end, _ = self._connect_ctx()
            info_end = self._inspect_card_craft_dialog(ctx_end) if ctx_end is not None else None
            craft_num = info_end.get("craft_num") if info_end else craft_num

        safety_log["craft_num_after"] = craft_num
        if isinstance(craft_num, int) and craft_num > 1:
            # Ensure we never overflow beyond available copies of the chosen finish
            avail_this = {1: basic, 2: glossy, 3: royal}.get(cur_prem or desired_prem, 0)
            if craft_num > avail_this or (not allow_royal and cur_prem == 3):
                self._cancel_craft_dialog(hwnd, steps)
                return (
                    False,
                    tr("crafting.block_quantity", craft_num=craft_num, avail_this=avail_this),
                    safety_log,
                )

        return True, "", safety_log

    def _pick_craft_confirm_button(
        self, ctx: Optional[OwnedContext], is_craft: bool, dlg_ui: Any
    ) -> Tuple[Optional[OwnedRef], str]:
        """Locate the exact Generate/Dismantle confirm button (never Boost, Cancel, or +/-)."""
        if ctx is not None:
            info = self._inspect_card_craft_dialog(ctx)
            if info is not None:
                direct_candidates = (
                    [("m_CraftButton", info.get("craft_btn"))]
                    if is_craft
                    else [
                        ("m_DestructiveButton", info.get("destructive_btn")),
                        ("m_CraftButton", info.get("craft_btn")),
                    ]
                )
                for bname, bref in direct_candidates:
                    if (
                        isinstance(bref, OwnedRef)
                        and _button_interactable(ctx, bref)
                        and _vp_center(bref) is not None
                    ):
                        return bref, bname

        def _is_non_confirm(b: Any) -> bool:
            lbl = (b.match_label or "").strip().lower()
            gp = (b.go_path or "").lower()
            if lbl in ("+", "-", "＋", "－"):
                return True
            return any(k in lbl or k in gp for k in _CRAFT_NON_CONFIRM_BTN_KEYS)

        safe_btns = [b for b in dlg_ui.buttons if b.btn_ref is not None and not _is_non_confirm(b)]
        confirm_words = ("yes", "ok", "确认", "确定")
        confirm_parts = ("generate", "craft", "生成", "合成") if is_craft else ("dismantle", "分解")
        matched = next(
            (b for b in safe_btns if button_has(b, confirm_words, parts=confirm_parts)),
            None,
        )
        if matched is None and len(safe_btns) == 1:
            matched = safe_btns[0]
        elif matched is None and len(safe_btns) >= 2:
            matched = max(safe_btns, key=lambda b: b.x)
        if matched is not None and matched.btn_ref is not None:
            return matched.btn_ref, matched.label
        return None, ""

    def _settle_post_craft_popups(
        self,
        hwnd: int,
        is_craft: bool,
        cid: int,
        rar_id: int,
        rar_str: str,
        iter_before_total: int,
        iter_before_cp: int,
        steps: List[str],
        timeout_sec: float = 15.0,
    ) -> Dict[str, Any]:
        """Wait for craft/dismantle animation, safely dismiss result & Secret Pack/reward popups,
        and confirm return to DeckEditViewController2 without ever clicking 'Go to Shop'."""
        start_ts = time.monotonic()
        deadline = start_ts + timeout_sec
        quiet_needed = 2.0 if (is_craft and rar_id >= 3) else 1.15
        popups_dismissed: List[str] = []
        secret_pack_detected = False
        resource_changed = False
        saw_any_popup = False
        clean_editor_since: Optional[float] = None
        stuck_popup_since: Optional[float] = None

        while time.monotonic() < deadline:
            now = time.monotonic()
            post_ui = self.actuator.read_ui(include_duel_field=False)

            # Check live memory resource delta
            if not resource_changed:
                cur_snap, _ = self._snapshot_card_craft_state(cid, rar_id)
                if cur_snap is not None:
                    cur_total = cur_snap["owned"]["total"]
                    cur_cp = cur_snap["rarity_cp"]
                    if is_craft and (cur_total > iter_before_total or cur_cp < iter_before_cp):
                        resource_changed = True
                    elif (not is_craft) and (cur_total < iter_before_total or cur_cp > iter_before_cp):
                        resource_changed = True

            all_views = list(post_ui.dialog_stack) + list(post_ui.content_stack[-2:])
            views_lower = " ".join(all_views).lower()
            texts_lower = " ".join(post_ui.dialog_texts).lower()

            is_secret_pack_view = any(
                k in views_lower
                for k in ("secretpack", "pickup", "obtain", "reward", "unlock", "cardpack")
            )
            is_secret_pack_text = any(
                k in texts_lower
                for k in (
                    "secret pack",
                    "free pack",
                    "go to shop",
                    "shop",
                    "秘密包",
                    "秘密卡包",
                    "免费卡包",
                    "商店",
                    "シークレットパック",
                )
            )
            if is_secret_pack_view or is_secret_pack_text:
                secret_pack_detected = True

            has_overlay = bool(post_ui.dialog_stack) or is_secret_pack_view
            is_on_editor = (
                (not has_overlay)
                and bool(post_ui.content_stack)
                and ("DeckEditViewController2" in post_ui.content_stack[-1])
            )

            if has_overlay:
                saw_any_popup = True
                clean_editor_since = None
                clicked = False

                # Direct IL2CPP close for CardCraftResultDialog if present
                ctx_p, _ = self._connect_ctx()
                if ctx_p is not None and any("CardCraftResultDialog" in d for d in post_ui.dialog_stack):
                    res_vc = self._find_top_dialog_vc(ctx_p, "CardCraftResultDialog")
                    cb = res_vc.try_get("m_CloseButton") if isinstance(res_vc, OwnedRef) else None
                    if (
                        isinstance(cb, OwnedRef)
                        and _button_interactable(ctx_p, cb)
                        and _vp_center(cb) is not None
                    ):
                        ok_c, _ = self._click_selection_btn(
                            hwnd, cb, "CloseCraftResult(m_CloseButton)", steps, strict_hover=False, post_wait=0.55
                        )
                        if ok_c:
                            popups_dismissed.append("CardCraftResultDialog:m_CloseButton")
                            stuck_popup_since = None
                            clicked = True

                if not clicked and post_ui.buttons:
                    # Strictly exclude any button that navigates to Shop / opens packs / boosts
                    safe_btns = [
                        b
                        for b in post_ui.buttons
                        if b.btn_ref is not None
                        and not button_has(b, _CRAFT_SHOP_FORBIDDEN_KEYS, parts=_CRAFT_SHOP_FORBIDDEN_PARTS, in_path=True)
                    ]

                    # Priority 1: explicit Close / Later / Cancel / Back / No / BackShortcut
                    chosen = next(
                        (
                            b
                            for b in safe_btns
                            if button_has(b, _CRAFT_SAFE_DISMISS_KEYS, in_path=True)
                        ),
                        None,
                    )

                    # Priority 2: OK / Confirm (only if not a multi-button Secret Pack / Shop choice)
                    if chosen is None and not (is_secret_pack_text and len(safe_btns) >= 2):
                        chosen = next(
                            (
                                b
                                for b in safe_btns
                                if button_has(b, _CRAFT_OK_KEYS, in_path=True)
                            ),
                            None,
                        )

                    # Priority 3: for Secret Pack / Shop 2-button dialog where labels are generic, pick leftmost safe button (cancel/later side)
                    if chosen is None and (is_secret_pack_view or is_secret_pack_text):
                        if len(safe_btns) == 1:
                            chosen = safe_btns[0]
                        elif len(safe_btns) >= 2:
                            chosen = min(safe_btns, key=lambda b: b.x)
                    elif chosen is None and len(safe_btns) == 1:
                        chosen = safe_btns[0]

                    if chosen is not None and chosen.btn_ref is not None:
                        tag = "DismissSecretPack" if (is_secret_pack_view or is_secret_pack_text) else "CloseResult"
                        ok_d, _ = self._click_selection_btn(
                            hwnd,
                            chosen.btn_ref,
                            f"{tag}({chosen.label})",
                            steps,
                            strict_hover=False,
                            post_wait=0.55,
                        )
                        if ok_d:
                            popups_dismissed.append(f"{post_ui.top_view}:{chosen.label}")
                            stuck_popup_since = None
                            clicked = True

                if not clicked:
                    if stuck_popup_since is None:
                        stuck_popup_since = now
                    elif now - stuck_popup_since >= 2.6:
                        # SecretPackObtainViewController or full-screen unlock animation may accept ESC / back shortcut
                        send_custom_input(hwnd, "key", key="ESC", post_wait_ms=500)
                        steps.append(f"key[ESC_{post_ui.top_view}]")
                        popups_dismissed.append(f"{post_ui.top_view}:ESC")
                        stuck_popup_since = now
                    else:
                        time.sleep(0.22)
                continue

            # No overlay active
            stuck_popup_since = None
            if is_on_editor:
                if clean_editor_since is None:
                    clean_editor_since = now
                elapsed_clean = now - clean_editor_since
                if resource_changed and rar_id < 3 and "CardCraftResultDialog:m_CloseButton" in popups_dismissed:
                    break
                if resource_changed and elapsed_clean >= quiet_needed:
                    break
                if saw_any_popup and elapsed_clean >= 1.6:
                    break
                if (now - start_ts) >= 6.0 and elapsed_clean >= 1.5:
                    break
            time.sleep(0.2)

        final_ui = self.actuator.read_ui(include_duel_field=False)
        back_in_editor = (
            (not final_ui.dialog_stack)
            and bool(final_ui.content_stack)
            and ("DeckEditViewController2" in final_ui.content_stack[-1])
        )
        return {
            "popups_dismissed": popups_dismissed,
            "secret_pack_detected": secret_pack_detected,
            "resource_changed": resource_changed,
            "back_in_editor": back_in_editor,
            "final_top_view": final_ui.top_view,
        }

    def _act_craft_or_dismantle(
        self,
        hwnd: int,
        is_craft: bool,
        card: str,
        count: int,
        confirm: bool,
        steps: List[str],
        allow_royal: bool = False,
    ) -> DeckActionResult:
        act_name = "craft_card" if is_craft else "dismantle_card"
        craft_op = "craft" if is_craft else "dismantle"
        if not card.strip():
            return DeckActionResult(ok=False, action=act_name, message=tr(f"crafting.{craft_op}_needs_card"))

        resolved = self.resolve_card(card)
        if resolved is None:
            return DeckActionResult(ok=False, action=act_name, message=tr("deck_edit.card_unresolved", card=card))
        cid, cn_name, game_name = resolved

        before_snap, err = self._snapshot_card_craft_state(cid)
        if before_snap is None:
            return DeckActionResult(ok=False, action=act_name, message=err)

        before_owned = before_snap["owned"]
        before_cp_all = before_snap["cp"]
        rar_id = before_snap["rarity_id"]
        rar_str = before_snap["rarity"]
        cur_cp = before_snap["rarity_cp"]

        owned = before_owned["total"]
        dismantleable = before_owned["dismantleable"]
        basic_cnt = before_owned["basic"]
        glossy_cnt = before_owned["glossy"]
        royal_cnt = before_owned["royal"]
        safe_dismantleable = dismantleable if allow_royal else (basic_cnt + glossy_cnt)
        multi_finish = sum(1 for x in (basic_cnt, glossy_cnt, royal_cnt) if x > 0) > 1

        unit_cp = (
            self._craft_cost_for_rarity(rar_id)
            if is_craft
            else self._dismantle_return_for(rar_id, 1)
        )
        total_cp = unit_cp * count

        preview_details: Dict[str, Any] = {
            "cid": cid,
            "cn_name": cn_name,
            "game_name": game_name,
            "rarity": rar_str,
            "count": count,
            "unit_cp": unit_cp,
            "total_cp": total_cp,
            "current_cp": cur_cp,
            "before_cp": dict(before_cp_all),
            "before_rarity_cp": cur_cp,
            "owned": owned,
            "dismantleable": dismantleable,
            "before_owned": dict(before_owned),
            "multi_finish": multi_finish,
            "allow_royal": allow_royal,
        }

        if not confirm:
            owned_desc = self._format_owned_breakdown(before_owned)
            if is_craft:
                delta_desc = tr(
                    "crafting.craft_cost",
                    total_cp=total_cp,
                    rar_str=rar_str,
                    cur_cp=cur_cp,
                    owned_desc=owned_desc,
                )
            else:
                royal_note = (
                    tr("crafting.royal_protected", royal_cnt=royal_cnt)
                    if royal_cnt > 0 and not allow_royal
                    else ""
                )
                delta_desc = (
                    tr(
                        "crafting.dismantle_return",
                        total_cp=total_cp,
                        rar_str=rar_str,
                        owned_desc=owned_desc,
                        safe_dismantleable=safe_dismantleable,
                        royal_note=royal_note,
                    )
                )
            return DeckActionResult(
                ok=True,
                action=act_name,
                dry_run=True,
                message=(
                    tr(
                        f"crafting.{craft_op}_preview",
                        count=count,
                        cn_name=cn_name,
                        cid=cid,
                        rar_str=rar_str,
                        delta_desc=delta_desc,
                    )
                ),
                details=preview_details,
            )

        if is_craft and cur_cp < total_cp:
            return DeckActionResult(
                ok=False,
                action=act_name,
                message=tr(
                    "crafting.cp_short",
                    rar_str=rar_str,
                    count=count,
                    cn_name=cn_name,
                    total_cp=total_cp,
                    cur_cp=cur_cp,
                ),
                details=preview_details,
            )
        if not is_craft and dismantleable < count:
            return DeckActionResult(
                ok=False,
                action=act_name,
                message=(
                    tr(
                        "crafting.dismantle_too_many",
                        cn_name=cn_name,
                        dismantleable=dismantleable,
                        before_owned=self._format_owned_breakdown(before_owned),
                        count=count,
                    )
                ),
                details=preview_details,
            )
        if not is_craft and (not allow_royal) and royal_cnt > 0 and safe_dismantleable < count:
            return DeckActionResult(
                ok=False,
                action=act_name,
                message=(
                    tr(
                        "crafting.block_royal_default",
                        cn_name=cn_name,
                        before_owned=self._format_owned_breakdown(before_owned),
                        safe_dismantleable=safe_dismantleable,
                        count=count,
                    )
                ),
                details=preview_details,
            )

        # Select card into DetailView
        sel_res = self._act_select_card(hwnd, str(cid), steps)
        if not sel_res.ok:
            return DeckActionResult(
                ok=False,
                action=act_name,
                message=tr("crafting.select_failed", message=sel_res.message),
                steps=steps,
                details=preview_details,
            )

        clicked_iterations = 0
        all_popups_dismissed: List[str] = []
        any_secret_pack = False
        dismantle_safety_logs: List[Dict[str, Any]] = []
        warnings: List[str] = []
        abort_reason = ""

        for idx in range(count):
            iter_snap, snap_err = self._snapshot_card_craft_state(cid, rar_id)
            if iter_snap is None:
                abort_reason = snap_err or tr("crafting.resources_failed")
                break
            iter_owned = iter_snap["owned"]
            iter_before_total = iter_owned["total"]
            iter_before_cp = iter_snap["rarity_cp"]

            # Re-verify Royal guard before every single dismantle iteration
            if not is_craft and (not allow_royal) and (iter_owned["basic"] + iter_owned["glossy"]) <= 0:
                abort_reason = (
                    tr("crafting.stopped_for_royal", idx=idx + 1, iter_owned=self._format_owned_breakdown(iter_owned))
                )
                break

            ctx, err = self._connect_ctx()
            if ctx is None:
                abort_reason = err
                break
            vc = self._find_deck_editor_vc(ctx)
            if vc is None:
                abort_reason = tr("crafting.no_editor")
                break
            det = vc.try_get("m_DetailView")
            ma = det.try_get("m_MenuArea") if isinstance(det, OwnedRef) else None
            widget = (
                ma.try_get("m_CraftCreateButton" if is_craft else "m_CraftDismantleButton")
                if isinstance(ma, OwnedRef)
                else None
            )
            if not _craft_widget_interactable(ctx, widget):
                abort_reason = tr(f"crafting.{craft_op}_button_disabled", cn_name=cn_name)
                break
            btn = _craft_widget_button(widget)
            assert btn is not None
            ok1, err1 = self._click_selection_btn(
                hwnd, btn, tr(f"crafting.{craft_op}_step", cn_name=cn_name), steps, post_wait=0.55
            )
            if not ok1:
                abort_reason = err1
                break

            # Wait for CardCraftDialog / CommonDialogViewController
            deadline = time.monotonic() + 5.0
            dlg_ui = self.actuator.read_ui(include_duel_field=False)
            while time.monotonic() < deadline:
                dlg_ui = self.actuator.read_ui(include_duel_field=False)
                if dlg_ui.dialog_stack and dlg_ui.buttons:
                    break
                time.sleep(0.15)

            if not dlg_ui.dialog_stack or not dlg_ui.buttons:
                abort_reason = tr(f"crafting.{craft_op}_no_dialog")
                break

            # Multi-finish & quantity safety verification for dismantle
            if not is_craft:
                ok_safe, safe_err, safe_log = self._ensure_safe_dismantle_dialog_state(
                    hwnd=hwnd,
                    cid=cid,
                    iter_owned=iter_owned,
                    allow_royal=allow_royal,
                    steps=steps,
                    dlg_ui=dlg_ui,
                )
                dismantle_safety_logs.append(safe_log)
                if not ok_safe:
                    abort_reason = safe_err
                    break
                # Refresh dlg_ui after any finish/qty switch clicks
                dlg_ui = self.actuator.read_ui(include_duel_field=False)

            if is_craft and not self._set_craft_quantity(hwnd, cid, count, steps):
                self._cancel_craft_dialog(hwnd, steps)
                abort_reason = tr("crafting.craft_quantity_failed", count=count)
                break

            ctx_c, _ = self._connect_ctx()
            confirm_ref, confirm_lbl = self._pick_craft_confirm_button(ctx_c, is_craft, dlg_ui)
            if confirm_ref is None:
                self._cancel_craft_dialog(hwnd, steps)
                abort_reason = tr(f"crafting.{craft_op}_no_confirm")
                break

            ok2, err2 = self._click_selection_btn(
                hwnd, confirm_ref, tr(f"crafting.{craft_op}_confirm_step", confirm_lbl=confirm_lbl), steps, post_wait=0.8
            )
            if not ok2:
                abort_reason = err2
                break

            clicked_iterations += 1

            # Wait for animation, Secret Pack / reward / result popups, and ClientWork sync
            settle = self._settle_post_craft_popups(
                hwnd=hwnd,
                is_craft=is_craft,
                cid=cid,
                rar_id=rar_id,
                rar_str=rar_str,
                iter_before_total=iter_before_total,
                iter_before_cp=iter_before_cp,
                steps=steps,
            )
            all_popups_dismissed.extend(settle["popups_dismissed"])
            if settle["secret_pack_detected"]:
                any_secret_pack = True
            if not settle["resource_changed"]:
                warnings.append(
                    tr(f"crafting.{craft_op}_no_change_yet", idx=idx + 1, rar_str=rar_str)
                )
            if not settle["back_in_editor"]:
                abort_reason = (
                    tr(f"crafting.{craft_op}_not_back", idx=idx + 1, final_top_view=settle['final_top_view'])
                )
                break
            if is_craft:
                break

        # Final authoritative before/after memory verification (brief sync poll if needed)
        after_snap, _ = self._snapshot_card_craft_state(cid, rar_id)
        if after_snap is None:
            after_snap = before_snap
        else:
            sync_dl = time.monotonic() + 1.5
            while time.monotonic() < sync_dl:
                if (
                    after_snap["owned"]["total"] != before_owned["total"]
                    or after_snap["rarity_cp"] != cur_cp
                ):
                    break
                if clicked_iterations == 0:
                    break
                time.sleep(0.2)
                tmp_snap, _ = self._snapshot_card_craft_state(cid, rar_id)
                if tmp_snap is not None:
                    after_snap = tmp_snap

        after_owned = after_snap["owned"]
        after_cp_all = after_snap["cp"]
        after_rarity_cp = after_snap["rarity_cp"]

        owned_delta = after_owned["total"] - before_owned["total"]
        cp_delta = after_rarity_cp - cur_cp
        finish_deltas = {
            "basic": after_owned["basic"] - before_owned["basic"],
            "glossy": after_owned["glossy"] - before_owned["glossy"],
            "royal": after_owned["royal"] - before_owned["royal"],
            "locked": after_owned["locked"] - before_owned["locked"],
        }
        verified_completed = max(0, owned_delta) if is_craft else max(0, -owned_delta)

        if not is_craft and not allow_royal and finish_deltas["royal"] < 0:
            warnings.append(
                tr("crafting.royal_lost", royal=finish_deltas['royal'])
            )

        expected_cp_ok = (cp_delta < 0) if is_craft else (cp_delta > 0 if unit_cp > 0 else cp_delta >= 0)
        if verified_completed == 0 and cp_delta == 0:
            ok_final = False
            if not abort_reason:
                abort_reason = (
                    tr(
                        f"crafting.{craft_op}_no_effect",
                        before=before_owned['total'],
                        after=after_owned['total'],
                        rar_str=rar_str,
                        cp_delta=cp_delta,
                    )
                )
        else:
            ok_final = (
                (verified_completed == count)
                and expected_cp_ok
                and (not abort_reason)
            )
            if verified_completed != count and not abort_reason:
                warnings.append(
                    tr("crafting.count_mismatch", verified_completed=verified_completed, count=count)
                )
            if not expected_cp_ok:
                warnings.append(
                    tr(
                        "crafting.cp_direction",
                        rar_str=rar_str,
                        cur_cp=cur_cp,
                        after_rarity_cp=after_rarity_cp,
                        cp_delta=cp_delta,
                    )
                )

        state = self.get_editor_state()
        fin_delta_parts = [
            f"{FINISH_LABELS[fid]}{finish_deltas[fname]:+d}"
            for fid, fname in ((1, "basic"), (2, "glossy"), (3, "royal"))
            if finish_deltas[fname] != 0
        ]
        fin_delta_s = f" ({', '.join(fin_delta_parts)})" if fin_delta_parts else ""
        summary_delta = (
            tr(
                "crafting.owned_change",
                before_owned=self._format_owned_breakdown(before_owned),
                after_owned=self._format_owned_breakdown(after_owned),
                fin_delta_s=fin_delta_s,
                rar_str=rar_str,
                cur_cp=cur_cp,
                after_rarity_cp=after_rarity_cp,
                cp_delta=cp_delta,
            )
        )
        if any_secret_pack:
            summary_delta += tr("crafting.popup_closed")

        if ok_final:
            msg = tr(
                f"crafting.{craft_op}_done",
                verified_completed=verified_completed,
                count=count,
                cn_name=cn_name,
                cid=cid,
                rar_str=rar_str,
                summary_delta=summary_delta,
            )
        else:
            reason_s = abort_reason or ("; ".join(warnings) if warnings else tr("crafting.not_as_expected"))
            msg = (
                tr(
                    f"crafting.{craft_op}_incomplete",
                    verified_completed=verified_completed,
                    count=count,
                    cn_name=cn_name,
                    cid=cid,
                    reason_s=reason_s,
                    summary_delta=summary_delta,
                )
            )
        if warnings and ok_final:
            msg += tr("crafting.notes", items='; '.join(warnings))

        result_details: Dict[str, Any] = {
            **preview_details,
            "completed": verified_completed,
            "clicked_iterations": clicked_iterations,
            "verified_completed": verified_completed,
            "after_owned": dict(after_owned),
            "owned_delta": owned_delta,
            "finish_deltas": finish_deltas,
            "after_cp": dict(after_cp_all),
            "after_rarity_cp": after_rarity_cp,
            "cp_delta": cp_delta,
            "popups_dismissed": all_popups_dismissed,
            "secret_pack_detected": any_secret_pack,
            "dismantle_safety": dismantle_safety_logs,
            "warnings": warnings,
            "abort_reason": abort_reason,
        }
        return DeckActionResult(
            ok=ok_final,
            action=act_name,
            message=msg,
            steps=steps,
            details=result_details,
            editor_state=state,
        )

    def _act_save(self, hwnd: int, steps: List[str]) -> DeckActionResult:
        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="save", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="save", message=tr("deck_edit.no_editor"))

        save_btn = vc.try_get("m_SaveButton")
        if not isinstance(save_btn, OwnedRef):
            return DeckActionResult(ok=False, action="save", message=tr("deck_edit.no_save_button"))

        ok1, err1 = self._click_selection_btn(
            hwnd, save_btn, "SaveDeck", steps, post_wait=0.7
        )
        if not ok1:
            return DeckActionResult(ok=False, action="save", message=err1, steps=steps)

        # Handle save confirmation / notice dialog if one pops up
        deadline = time.monotonic() + 6.0
        saw_dialog = False
        notices: List[str] = []
        while time.monotonic() < deadline:
            ui = self.actuator.read_ui(include_duel_field=False)
            if ui.dialog_stack and ui.buttons:
                saw_dialog = True
                on_buttons = {t for b in ui.buttons for t in b.texts}
                notices.extend(t for t in ui.dialog_texts if t not in notices and t not in on_buttons)
                ok_btn = next(
                    (
                        b
                        for b in ui.buttons
                        if button_has(b, ("ok", "yes", "save", "确认", "确定", "保存", "关闭"))
                    ),
                    None,
                )
                if ok_btn is None and len(ui.buttons) == 1:
                    ok_btn = ui.buttons[0]
                if ok_btn is not None and ok_btn.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, ok_btn.btn_ref, f"SaveDialog({ok_btn.label})", steps, post_wait=0.5
                    )
                    continue
                break
            if saw_dialog:
                break
            time.sleep(0.25)

        state = self.get_editor_state()
        return DeckActionResult(
            ok=True,
            action="save",
            message=tr(
                "deck_edit.saved",
                deck_name=state.deck_name,
                main_count=state.main_count,
                extra_count=state.extra_count,
            )
            + (tr("deck_edit.save_notice", notice=" / ".join(notices)) if notices else ""),
            steps=steps,
            editor_state=state,
        )

    def _act_exit(
        self, hwnd: int, discard: bool, steps: List[str]
    ) -> DeckActionResult:
        ctx, err = self._connect_ctx()
        if ctx is None:
            return DeckActionResult(ok=False, action="exit", message=err)
        vc = self._find_deck_editor_vc(ctx)
        if vc is None:
            return DeckActionResult(ok=False, action="exit", message=tr("deck_edit.no_editor"))

        back_btn = vc.try_get("m_BackButton")
        if not isinstance(back_btn, OwnedRef):
            return DeckActionResult(ok=False, action="exit", message=tr("deck_edit.no_back_button"))

        # An earlier call without discard leaves the save prompt open, covering the Back button.
        if "SaveDialogViewController" not in self.actuator.read_ui(include_duel_field=False).dialog_stack:
            ok1, err1 = self._click_selection_btn(
                hwnd, back_btn, "BackFromEditor", steps, post_wait=0.6
            )
            if not ok1:
                return DeckActionResult(ok=False, action="exit", message=err1, steps=steps)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            ui = self.actuator.read_ui(include_duel_field=False)
            if "DeckEditViewController2" not in ui.content_stack:
                return DeckActionResult(
                    ok=True,
                    action="exit",
                    message=tr("deck_edit.exited", top_view=ui.top_view),
                    steps=steps,
                )
            if ui.dialog_stack and ui.buttons:
                if not discard:
                    dlg_txt = " / ".join(ui.dialog_texts[:4])
                    btns_s = ", ".join(b.label for b in ui.buttons)
                    return DeckActionResult(
                        ok=False,
                        action="exit",
                        message=(
                            tr("deck_edit.unsaved", dlg_txt=dlg_txt, btns_s=btns_s)
                        ),
                        steps=steps,
                        details={"dialog_texts": ui.dialog_texts, "buttons": [b.label for b in ui.buttons]},
                    )
                disc_btn = next(
                    (
                        b
                        for b in ui.buttons
                        if button_has(b, ("discard", "yes", "ok", "放弃", "不保存", "破弃", "确定"))
                    ),
                    None,
                )
                if disc_btn is None and len(ui.buttons) >= 2:
                    disc_btn = max(ui.buttons, key=lambda b: b.x)
                if disc_btn is not None and disc_btn.btn_ref is not None:
                    self._click_selection_btn(
                        hwnd, disc_btn.btn_ref, f"DiscardExit({disc_btn.label})", steps, post_wait=0.6
                    )
                    continue
            time.sleep(0.2)

        ui_final = self.actuator.read_ui(include_duel_field=False)
        exited = "DeckEditViewController2" not in ui_final.content_stack
        return DeckActionResult(
            ok=exited,
            action="exit",
            message=(
                tr("deck_edit.exited", top_view=ui_final.top_view)
                if exited
                else tr("deck_edit.exit_stuck", top_view=ui_final.top_view)
            ),
            steps=steps,
        )


# ----------------------------------------------------------------------
# Compact Chinese Formatters
# ----------------------------------------------------------------------


def format_account_summary(summary: AccountDeckSummary) -> str:
    if not summary.connected:
        return tr("ui.not_connected", error=summary.error)

    lines: List[str] = []
    total_gems = summary.gems_free + summary.gems_paid
    cp = summary.cp
    lines.append(
        tr("deck_view.account_title", game_lang=summary.game_lang or tr('common.unknown'))
    )
    lines.append(
        tr(
            "deck_view.gems",
            total_gems=total_gems,
            gems_free=summary.gems_free,
            gems_paid=summary.gems_paid,
            ur=cp.get('UR', 0),
            sr=cp.get('SR', 0),
            r=cp.get('R', 0),
            n=cp.get('N', 0),
        )
    )
    lines.append(
        tr(
            "deck_view.owned_kinds",
            owned_unique_cards=summary.owned_unique_cards,
            deck_count=summary.deck_count,
            deck_max=summary.deck_max,
            main_deck_id=summary.main_deck_id,
        )
    )
    if summary.decks:
        lines.append(tr("deck_view.deck_list", decks_count=len(summary.decks)))
        for d in summary.decks:
            star = "★" if d.is_main else " "
            reg_s = _reg_display_name(d.regulation_id, summary.regulations.get(d.regulation_id, ""))
            if d.cached_main_count is not None:
                status_s = (
                    tr(
                        "deck_view.deck_counts",
                        cached_main_count=d.cached_main_count,
                        cached_extra_count=d.cached_extra_count,
                    )
                    + (tr("deck_view.deck_illegal", illegal_count=d.illegal_count) if d.illegal_count else tr("deck_view.deck_legal"))
                )
            else:
                status_s = tr("deck_view.not_loaded")
            lines.append(f"  {star} [{d.deck_id}] {d.name} | {reg_s} | {status_s}")
    else:
        lines.append(tr("deck_view.deck_list_empty"))
    return "\n".join(lines)


def _format_audit_lines(audit: DeckAudit) -> List[str]:
    lines: List[str] = []
    verdict = tr("deck_view.legal") if audit.is_legal else tr("deck_view.illegal", issues_count=len(audit.issues))
    lines.append(
        tr(
            "deck_view.audit",
            reg_id=audit.reg_id,
            verdict=verdict,
            main_count=audit.main_count,
            extra_count=audit.extra_count,
        )
    )
    for iss in audit.issues:
        lines.append(f"  - {iss}")
    need_cp = {k: v for k, v in audit.craft_cost.items() if v > 0}
    if need_cp:
        cp_s = ", ".join(f"{k}={v}" for k, v in need_cp.items())
        lines.append(tr("deck_view.craft_total", cp_s=cp_s))
    return lines


def _format_deck_card_groups(
    main_cards: List[DeckCardEntry],
    extra_cards: List[DeckCardEntry],
    game_lang: str,
) -> List[str]:
    lines: List[str] = []

    def _fmt_entry(e: DeckCardEntry) -> str:
        disp = _fmt_card_display(e.cn_name, e.game_name, game_lang)
        rar = f"[{e.rarity}]" if e.rarity else ""
        ban = f"{e.banlist_tag}" if e.banlist_tag else ""
        own_warn = tr("deck_view.only_owned", owned=e.owned) if e.owned < e.count else tr("deck_view.owned", owned=e.owned)
        return f"  {e.count}x {disp} {rar}{ban} cid={e.cid}{own_warn}"

    for cat_key, title in (("monster", tr("deck_view.monster")), ("spell", tr("deck_view.spell")), ("trap", tr("deck_view.trap"))):
        grp = [c for c in main_cards if c.category == cat_key]
        if grp:
            tot = sum(c.count for c in grp)
            lines.append(tr("deck_view.main_section", title=title, tot=tot))
            for c in grp:
                lines.append(_fmt_entry(c))

    if extra_cards:
        tot_e = sum(c.count for c in extra_cards)
        lines.append(tr("deck_view.extra_section", tot_e=tot_e))
        for c in extra_cards:
            lines.append(_fmt_entry(c))
    return lines


def format_deck_detail(detail: DeckDetailResult) -> str:
    if not detail.ok:
        return tr("deck_view.detail_failed", error=detail.error)
    lines: List[str] = [
        tr(
            "deck_view.detail_title",
            name=detail.name,
            deck_id=detail.deck_id,
            regulation_id=detail.regulation_id,
            source=detail.source,
        )
    ]
    if not detail.cards_loaded:
        lines.append(detail.message or tr("deck_view.detail_not_loaded"))
        return "\n".join(lines)

    if detail.audit:
        lines.extend(_format_audit_lines(detail.audit))
    lines.extend(
        _format_deck_card_groups(detail.main_cards, detail.extra_cards, detail.game_lang)
    )
    return "\n".join(lines)


def format_inventory_search(result: InventorySearchResult) -> str:
    if not result.ok:
        return tr("deck_view.query_failed", error=result.error)
    cp = result.cp
    lines: List[str] = [
        tr(
            "deck_view.query_title",
            query=result.query or '*',
            total_matches=result.total_matches,
            items_count=len(result.items),
        ),
        tr("deck_view.cp", ur=cp.get('UR', 0), sr=cp.get('SR', 0), r=cp.get('R', 0), n=cp.get('N', 0)),
    ]
    if not result.items:
        lines.append(tr("deck_view.no_cards"))
        return "\n".join(lines)
    for it in result.items:
        disp = _fmt_card_display(it.cn_name, it.game_name, result.game_lang)
        rar = f"[{it.rarity}]" if it.rarity else ""
        ban = it.banlist_tag
        finish_parts = []
        if it.glossy:
            finish_parts.append(tr("deck_view.glossy", glossy=it.glossy))
        if it.royal:
            finish_parts.append(tr("deck_view.royal", royal=it.royal))
        if it.locked_total:
            finish_parts.append(tr("deck_view.locked", locked_total=it.locked_total))
        extra_s = f" ({', '.join(finish_parts)})" if finish_parts else ""
        lines.append(
            tr(
                "deck_view.inventory_row",
                disp=disp,
                rar=rar,
                ban=ban,
                total_owned=it.total_owned,
                dismantleable=it.dismantleable,
                extra_s=extra_s,
                cid=it.cid,
            )
        )
    return "\n".join(lines)


def format_card_check(items: List[CardCheckItem], game_lang: str = "") -> str:
    if not items:
        return tr("deck_view.check_empty")
    lines: List[str] = [tr("deck_view.check_title", items_count=len(items))]
    for it in items:
        if not it.found:
            lines.append(f"  ✗ {it.query}: {it.error or tr('common.not_found')}")
            continue
        disp = _fmt_card_display(it.cn_name, it.game_name, game_lang)
        rar = f"[{it.rarity}]" if it.rarity else ""
        lines.append(
            tr(
                "deck_view.check_row",
                disp=disp,
                rar=rar,
                banlist_tag=it.banlist_tag,
                owned=it.owned,
                dismantleable=it.dismantleable,
                craft_cost=it.craft_cost,
                cid=it.cid,
            )
        )
    return "\n".join(lines)


def format_editor_state(state: DeckEditorState) -> str:
    if not state.ok or not state.in_editor:
        return tr("deck_view.editor_not_ready", error=state.error)
    cp = state.cp
    unowned_s = (
        tr("common.on") if state.show_unowned is True else (tr("common.off") if state.show_unowned is False else tr("common.unknown"))
    )
    lines: List[str] = [
        tr(
            "deck_view.editor_title",
            deck_name=state.deck_name,
            deck_id=state.deck_id,
            regulation_id=state.regulation_id,
            game_lang=state.game_lang,
        ),
        tr(
            "deck_view.editor_status",
            ur=cp.get('UR', 0),
            sr=cp.get('SR', 0),
            r=cp.get('R', 0),
            n=cp.get('N', 0),
            search_keyword=state.search_keyword,
            unowned_s=unowned_s,
        ),
    ]
    if state.audit:
        lines.extend(_format_audit_lines(state.audit))

    if state.selected_card:
        sc = state.selected_card
        disp = _fmt_card_display(sc.cn_name, sc.game_name, state.game_lang)
        lines.append(
            tr(
                "deck_view.selected",
                disp=disp,
                rarity=sc.rarity,
                banlist_tag=sc.banlist_tag,
                cid=sc.cid,
                owned=sc.owned,
                dismantleable=sc.dismantleable,
                can_add='✓' if sc.can_add else '✗',
                can_remove='✓' if sc.can_remove else '✗',
                can_craft='✓' if sc.can_craft else '✗',
                can_dismantle='✓' if sc.can_dismantle else '✗',
            )
        )

    lines.extend(
        _format_deck_card_groups(state.main_cards, state.extra_cards, state.game_lang)
    )

    if state.visible_collection:
        lines.append(tr("deck_view.pool", visible_collection_count=len(state.visible_collection)))
        for vc in state.visible_collection[:20]:
            disp = _fmt_card_display(vc.cn_name, vc.game_name, state.game_lang)
            rar = f"[{vc.rarity}]" if vc.rarity else ""
            lines.append(
                tr(
                    "deck_view.pool_row",
                    index=vc.index,
                    disp=disp,
                    rar=rar,
                    banlist_tag=vc.banlist_tag,
                    owned=vc.owned,
                    cid=vc.cid,
                    x=int(vc.x),
                    y=int(vc.y),
                )
            )
        if len(state.visible_collection) > 20:
            lines.append(tr("deck_view.pool_more", visible_collection_count=len(state.visible_collection) - 20))
    else:
        lines.append(tr("deck_view.pool_empty"))
    return "\n".join(lines)
