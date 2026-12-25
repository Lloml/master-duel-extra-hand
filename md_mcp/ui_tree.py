"""Zero-OCR Unity UI tree & active SelectionButton reader for Master Duel.

Reads Unity native GameObject / Transform / TMP_Text / SelectorManager state strictly read-only
to enumerate live clickable buttons and visible dialog text across all Master Duel screens
(Home lobby, Solo gates/chapters, Duel matchmaking, Coin-toss / First-Second selection,
ResultView, SettingMenu, CommonDialog / SystemDialog popups, etc.).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .i18n import tr
from .il2cpp import OwnedContext, OwnedRef

# Unity 2022 x64 IL2CPP native layout offsets (live-verified on Master Duel):
#   Managed UnityEngine.Object + 0x10 -> native Object* (Component*)
#   native Component* + 0x18          -> GCHandle/ScriptingObject slot -> deref -> Il2CppObject*
#   native Component* + 0x20          -> native GameObject*
#   native GameObject* + 0x20         -> m_Component.m_data (ComponentPair[]: 16B each, comp* at +8)
#   native GameObject* + 0x30         -> m_Component.m_size (u32)
#   native GameObject* + 0x46         -> m_IsActive (u8)
#   native GameObject* + 0x50         -> m_Name (const char*)
#   native Transform* + 0x48          -> m_Children.m_data (Transform*[])
#   native Transform* + 0x58          -> m_Children.m_size (u32)
#   native Transform* + 0x68          -> m_Father (Transform*)
_PTR_MIN = 0x10000
_PTR_MAX = 0x7FFFFFFFFFFF

_LATIN_LETTER = "[a-z\u00df-\u024f]"

# Icon-only buttons with empty TMP_Text: object path, word the click code looks for, message id of the shown label
_ICON_LABEL_HINTS: Tuple[Tuple[str, str, str], ...] = (
    ("PagerLR/NextButton", "下一页", "ui.icon_next_page"),
    ("RootPage/NextButton", "下一页", "ui.icon_next_page"),
    ("PagerLR/PrevButton", "上一页", "ui.icon_previous_page"),
    ("RootPage/PrevButton", "上一页", "ui.icon_previous_page"),
    ("ButtonFirst", "先攻", "ui.icon_go_first"),
    ("ButtonSecond", "后攻", "ui.icon_go_second"),
    ("BackButton", "返回", "ui.icon_back"),
    ("ButtonBack", "返回", "ui.icon_back"),
    ("CloseButton", "关闭", "ui.icon_close"),
    ("ButtonClose", "关闭", "ui.icon_close"),
    ("RetryButton", "重试", "ui.icon_retry"),
    ("NextButton", "确认", "ui.icon_confirm"),
    ("CancelButton", "取消", "ui.icon_cancel"),
    ("DecideButton", "确定", "ui.icon_ok"),
    ("DecisionButton", "确定", "ui.icon_ok"),
    ("SurrenderButton", "投降", "ui.icon_surrender"),
    ("ButtonPlay", "开始", "ui.icon_start"),
    ("DuelLogButon", "决斗日志", "ui.icon_duel_log"),
    ("DuelLogButton", "决斗日志", "ui.icon_duel_log"),
    ("AttachedEffectButon", "效果一览", "ui.icon_effect_list"),
    ("AttachedEffectButton", "效果一览", "ui.icon_effect_list"),
)

_IGNORED_GROUPS = {
    "DuelInputBlocker",
    "CharacterGroup",
    "Ground",
    "SoloTransition",
}


def _valid_ptr(p: int) -> bool:
    return _PTR_MIN < p < _PTR_MAX and (p & 7) == 0


def _vp_center_raw(btn: Any) -> Optional[Tuple[float, float]]:
    if not isinstance(btn, OwnedRef):
        return None
    vp = btn.try_get("viewPoints")
    if not isinstance(vp, OwnedRef):
        return None
    arr = vp.as_array(8)
    if not arr:
        return None
    pts: List[Tuple[float, float]] = []
    for v in arr:
        if isinstance(v, OwnedRef):
            x = v.try_get("x")
            y = v.try_get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                pts.append((float(x), float(y)))
    if not pts or all(p == (0.0, 0.0) for p in pts):
        return None
    return (
        sum(p[0] for p in pts) / len(pts),
        sum(p[1] for p in pts) / len(pts),
    )


def go_from_component(ctx: OwnedContext, comp: Any) -> int:
    """Return native Unity GameObject* from a managed Component OwnedRef (0 if invalid)."""
    if not isinstance(comp, OwnedRef) or not comp.a:
        return 0
    try:
        native_comp = ctx.ptr(comp.a + 0x10)
        if not _valid_ptr(native_comp):
            return 0
        go = ctx.ptr(native_comp + 0x20)
        return go if _valid_ptr(go) else 0
    except Exception:
        return 0


def go_name(ctx: OwnedContext, go: int) -> str:
    if not _valid_ptr(go):
        return ""
    try:
        np = ctx.ptr(go + 0x50)
        if not (_PTR_MIN < np < _PTR_MAX):
            return ""
        s = ctx.cstring(np, cached=False)
        return s if len(s) <= 120 else s[:120]
    except Exception:
        return ""


def go_is_active(ctx: OwnedContext, go: int) -> bool:
    if not _valid_ptr(go):
        return False
    try:
        return bool(ctx.bytes(go + 0x46, 1)[0])
    except Exception:
        return False


def go_parent_name(ctx: OwnedContext, go: int) -> str:
    if not _valid_ptr(go):
        return ""
    try:
        arr = ctx.ptr(go + 0x20)
        cnt = ctx.ptr(go + 0x30) & 0xFFFFFFFF
        if cnt == 0 or cnt > 64 or not _valid_ptr(arr):
            return ""
        tf = ctx.ptr(arr + 8)
        if not _valid_ptr(tf):
            return ""
        ftf = ctx.ptr(tf + 0x68)
        if not _valid_ptr(ftf):
            return ""
        pgo = ctx.ptr(ftf + 0x20)
        return go_name(ctx, pgo)
    except Exception:
        return ""


def collect_go_texts(
    ctx: OwnedContext,
    go: int,
    max_depth: int = 4,
    max_texts: int = 16,
    _depth: int = 0,
    _out: Optional[List[str]] = None,
) -> List[str]:
    """Recursively collect visible TMP_Text / Unity Text strings under an active GameObject."""
    if _out is None:
        _out = []
    if _depth > max_depth or len(_out) >= max_texts or not _valid_ptr(go):
        return _out
    if not go_is_active(ctx, go):
        return _out
    try:
        arr = ctx.ptr(go + 0x20)
        cnt = ctx.ptr(go + 0x30) & 0xFFFFFFFF
    except Exception:
        return _out
    if cnt == 0 or cnt > 64 or not _valid_ptr(arr):
        return _out

    tf = 0
    for i in range(cnt):
        try:
            cp = ctx.ptr(arr + i * 16 + 8)
            if i == 0:
                tf = cp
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
            cn = ctx.name(k)
            if (
                "TextMeshPro" in cn
                or "TMP_Text" in cn
                or "ExtendedText" in cn
                or cn.endswith(".Text")
            ):
                txt = OwnedRef(ctx, mp, k).try_any("m_text", "m_Text", "text", default="")
                if isinstance(txt, str) and txt.strip():
                    clean = re.sub(r"<[^>]+>", "", txt)
                    clean = " ".join(clean.split()).strip()
                    if clean and clean not in _out:
                        _out.append(clean)
                        if len(_out) >= max_texts:
                            return _out
        except Exception:
            continue

    if _valid_ptr(tf) and _depth < max_depth and len(_out) < max_texts:
        try:
            carr = ctx.ptr(tf + 0x48)
            ccnt = ctx.ptr(tf + 0x58) & 0xFFFFFFFF
            if 0 < ccnt <= 40 and _valid_ptr(carr):
                for ci in range(ccnt):
                    if len(_out) >= max_texts:
                        break
                    ctf = ctx.ptr(carr + ci * 8)
                    if not _valid_ptr(ctf):
                        continue
                    cgo = ctx.ptr(ctf + 0x20)
                    if _valid_ptr(cgo):
                        collect_go_texts(ctx, cgo, max_depth, max_texts, _depth + 1, _out)
        except Exception:
            pass
    return _out


@dataclass
class UIButtonInfo:
    index: int
    label: str
    match_label: str = ""  # same in every output language; click code matches on this, never on label
    texts: List[str] = field(default_factory=list)
    go_path: str = ""
    group: str = ""
    priority: int = 0
    x: float = 0.0
    y: float = 0.0
    btn_ptr: int = 0
    btn_ref: Optional[OwnedRef] = field(default=None, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "label": self.label,
            "texts": self.texts,
            "go_path": self.go_path,
            "group": self.group,
            "priority": self.priority,
            "x": round(self.x, 1),
            "y": round(self.y, 1),
        }


@dataclass
class UISnapshot:
    connected: bool = False
    pid: Optional[int] = None
    in_duel: bool = False
    duel_over: bool = False
    content_stack: List[str] = field(default_factory=list)
    dialog_stack: List[str] = field(default_factory=list)
    top_view: str = ""
    dialog_texts: List[str] = field(default_factory=list)
    buttons: List[UIButtonInfo] = field(default_factory=list)
    signature: str = ""
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "pid": self.pid,
            "in_duel": self.in_duel,
            "duel_over": self.duel_over,
            "content_stack": self.content_stack,
            "dialog_stack": self.dialog_stack,
            "top_view": self.top_view,
            "dialog_texts": self.dialog_texts,
            "buttons": [b.to_dict() for b in self.buttons],
            "signature": self.signature,
            "error": self.error,
        }


def has_keyword(text: str, words: Iterable[str], parts: Iterable[str] = ()) -> bool:
    """Whether text contains a keyword. Latin `words` must stand alone; `parts` and CJK words match anywhere."""
    text = text.lower()
    return any(part in text for part in parts) or any(
        re.search(rf"(?<!{_LATIN_LETTER}){re.escape(word)}(?!{_LATIN_LETTER})", text) if word.isascii() else word in text
        for word in words
    )


def button_has(button: UIButtonInfo, words: Iterable[str], parts: Iterable[str] = (), in_path: bool = False) -> bool:
    """has_keyword() on a button's wording. Object paths run words together, so they match anywhere."""
    if button.texts:
        found = has_keyword(button.match_label, words, parts)
    else:
        found = has_keyword(button.match_label, (), (*words, *parts))
    return found or (in_path and has_keyword(button.go_path, (), (*words, *parts)))


def _synthesize_label(texts: List[str], go_path: str, group: str) -> Tuple[str, str]:
    """Return (label to show, label to match on)."""
    if texts:
        # Keep concise primary label (at most 2 text pieces)
        label = " | ".join(texts[:2])
        return label, label
    for key, word, message_id in _ICON_LABEL_HINTS:
        if key in go_path:
            return f"{tr(message_id)} ({go_path})", f"{word} ({go_path})"
    name = go_path or group
    return name or tr("ui.button"), name or "按钮"


def read_ui_snapshot_from_ctx(
    ctx: OwnedContext,
    pid: Optional[int] = None,
    viewport: Tuple[float, float] = (3200.0, 1800.0),
    include_duel_field: bool = False,
) -> UISnapshot:
    """Inspect ContentViewControllerManager, DialogViewControllerManager & active SelectorButtons."""
    snap = UISnapshot(connected=True, pid=pid)
    cw, ch = viewport
    if cw <= 0 or ch <= 0:
        cw, ch = 3200.0, 1800.0

    # 1. Read Content & Dialog ViewController stacks
    content_refs: List[OwnedRef] = []
    dialog_refs: List[OwnedRef] = []
    try:
        cvcm = ctx.get_class("YgomGame.Menu.ContentViewControllerManager").try_get("Instance")
        if isinstance(cvcm, OwnedRef):
            vs = cvcm.try_get("viewStack")
            if isinstance(vs, OwnedRef):
                content_refs = [x for x in vs.as_list(25) if isinstance(x, OwnedRef)]
                snap.content_stack = [x.class_name().split(".")[-1] for x in content_refs]
    except Exception:
        pass

    try:
        dvcm = ctx.get_class("YgomGame.Menu.DialogViewControllerManager").try_get("Instance")
        if isinstance(dvcm, OwnedRef):
            vs = dvcm.try_get("viewStack")
            if isinstance(vs, OwnedRef):
                dialog_refs = [x for x in vs.as_list(25) if isinstance(x, OwnedRef)]
                snap.dialog_stack = [x.class_name().split(".")[-1] for x in dialog_refs]
    except Exception:
        pass

    # Check if inside DuelClient
    try:
        dc = ctx.get_class("YgomGame.Duel.DuelClient").try_get("instance")
        if isinstance(dc, OwnedRef):
            w = dc.try_get("effectWorker")
            if isinstance(w, OwnedRef):
                snap.in_duel = True
                snap.duel_over = bool(w.try_get("duelOver", False))
    except Exception:
        pass

    if snap.dialog_stack:
        snap.top_view = snap.dialog_stack[-1]
    elif snap.content_stack:
        snap.top_view = snap.content_stack[-1]
    else:
        snap.top_view = "Unknown"

    # 2. Extract readable text from top Dialog (or top non-Duel Content VC)
    top_vc_ref: Optional[OwnedRef] = None
    if dialog_refs:
        top_vc_ref = dialog_refs[-1]
    elif content_refs and snap.content_stack[-1] != "DuelClient":
        top_vc_ref = content_refs[-1]

    if isinstance(top_vc_ref, OwnedRef):
        mv = top_vc_ref.try_get("m_View")
        go = go_from_component(ctx, mv)
        if go:
            snap.dialog_texts = collect_go_texts(ctx, go, max_depth=6, max_texts=16)

    # 3. Enumerate active, interactable, on-screen SelectionButtons from SelectorManager.clusters
    raw_buttons: List[Tuple[int, str, str, List[str], Tuple[float, float], OwnedRef]] = []
    max_dialog_prio = -1
    try:
        sm = ctx.get_class("YgomSystem.UI.SelectorManager")
        clusters = sm.try_get("clusters")
        if isinstance(clusters, OwnedRef):
            entries_ref = clusters.try_get("_entries")
            entries = entries_ref.as_array(80) if isinstance(entries_ref, OwnedRef) else []
            for e in entries:
                if not isinstance(e, OwnedRef):
                    continue
                cl = e.try_get("value")
                if not isinstance(cl, OwnedRef) or not bool(cl.try_get("activated", False)):
                    continue
                prio = cl.try_get("priority", 0)
                if not isinstance(prio, int):
                    prio = 0
                grps = cl.try_get("groups")
                if not isinstance(grps, OwnedRef):
                    continue
                for g in grps.as_list(25):
                    if not isinstance(g, OwnedRef):
                        continue
                    sels = g.try_get("selectors")
                    if not isinstance(sels, OwnedRef):
                        continue
                    for s in sels.as_list(25):
                        if not isinstance(s, OwnedRef) or not bool(s.try_get("isActivated", False)):
                            continue
                        grp = str(s.try_get("_groupLabel", "") or "")
                        if grp in _IGNORED_GROUPS:
                            continue
                        if not include_duel_field and grp in ("DuelMain", "PhaseButton", "CardCommandList"):
                            continue
                        items_ref = s.try_get("items")
                        if not isinstance(items_ref, OwnedRef):
                            continue
                        for it in items_ref.as_list(60):
                            if not isinstance(it, OwnedRef):
                                continue
                            cn = it.class_name()
                            if "SelectionButton" not in cn:
                                continue
                            if not bool(it.try_get("_interactable", False)):
                                continue
                            vp = _vp_center_raw(it)
                            if vp is None:
                                continue
                            if not (2.0 < vp[0] < cw - 2.0 and 2.0 < vp[1] < ch - 2.0):
                                continue
                            go = go_from_component(ctx, it)
                            if go and not go_is_active(ctx, go):
                                continue
                            nm = go_name(ctx, go) if go else ""
                            pnm = go_parent_name(ctx, go) if go else ""
                            go_path = f"{pnm}/{nm}" if (pnm and nm) else (nm or pnm)
                            txts = collect_go_texts(ctx, go, max_depth=4, max_texts=6) if go else []
                            raw_buttons.append((prio, grp, go_path, txts, vp, it))
                            if prio >= 4000 and prio > max_dialog_prio:
                                max_dialog_prio = prio
    except Exception:
        pass

    # If a modal dialog (CommonDialog / SystemDialog, prio >= 4000) is open, restrict buttons to it
    if snap.dialog_stack and max_dialog_prio >= 4000:
        raw_buttons = [b for b in raw_buttons if b[0] >= max_dialog_prio]
    elif snap.content_stack and snap.content_stack[-1] == "SettingMenuViewController":
        # When SettingMenu is open over DuelClient, only show SettingMenu cluster (prio >= 15)
        setting_btns = [b for b in raw_buttons if b[0] >= 15 or b[1] == "SettingMenu"]
        if setting_btns:
            raw_buttons = setting_btns

    # Deduplicate by button pointer / nearly identical screen center
    seen_ptrs: set[int] = set()
    deduped: List[Tuple[int, str, str, List[str], Tuple[float, float], OwnedRef]] = []
    # Sort: highest priority group first (except HeaderGroup back button put last), then top-to-bottom, left-to-right
    def _sort_key(b: Tuple[int, str, str, List[str], Tuple[float, float], OwnedRef]) -> Tuple[int, int, int, int]:
        prio, grp, go_path, _txts, vp, _ref = b
        is_header_back = 1 if (grp == "HeaderGroup" or "BackButton" in go_path) else 0
        return (is_header_back, -prio, -int(round(vp[1] / 30.0)), int(round(vp[0])))

    for b in sorted(raw_buttons, key=_sort_key):
        ptr = b[5].a
        if ptr in seen_ptrs:
            continue
        seen_ptrs.add(ptr)
        deduped.append(b)

    for idx, (prio, grp, go_path, txts, vp, ref) in enumerate(deduped):
        lbl, match_lbl = _synthesize_label(txts, go_path, grp)
        snap.buttons.append(
            UIButtonInfo(
                index=idx,
                label=lbl,
                match_label=match_lbl,
                texts=txts,
                go_path=go_path,
                group=grp,
                priority=prio,
                x=vp[0],
                y=vp[1],
                btn_ptr=ref.a,
                btn_ref=ref,
            )
        )

    btn_sig = ",".join(f"{b.group}:{b.label}" for b in snap.buttons[:15])
    snap.signature = (
        f"c={'/'.join(snap.content_stack)}|d={'/'.join(snap.dialog_stack)}|"
        f"duel={int(snap.in_duel)}{int(snap.duel_over)}|b={len(snap.buttons)}|{btn_sig}"
    )
    return snap


def format_ui_snapshot(snap: UISnapshot) -> str:
    """Render UISnapshot into a compact Chinese summary for LLM / CLI."""
    if not snap.connected:
        return tr("ui.not_connected", error=snap.error)
    lines: List[str] = []
    duel_tag = tr("ui.tag_duel_over") if snap.duel_over else (tr("ui.tag_in_duel") if snap.in_duel else tr("ui.tag_menu"))
    lines.append(tr("ui.view", top_view=snap.top_view, duel_tag=duel_tag))
    if snap.content_stack:
        lines.append(tr("ui.page_stack", items=' > '.join(snap.content_stack)))
    if snap.dialog_stack:
        lines.append(tr("ui.dialog_stack", items=' > '.join(snap.dialog_stack)))
    if snap.dialog_texts:
        # Keep readable lines (enough to surface Room ID / Spectator ID in RoomInfoViewController)
        lines.append(tr("ui.texts") + " / ".join(snap.dialog_texts[:14]))
    if snap.buttons:
        lines.append(tr("ui.buttons", buttons_count=len(snap.buttons)))
        for b in snap.buttons:
            grp_s = f"[{b.group}] " if b.group else ""
            lines.append(f"  {b.index}: {grp_s}{b.label} @({int(b.x)},{int(b.y)})")
    else:
        lines.append(tr("ui.no_buttons"))
    return "\n".join(lines)
