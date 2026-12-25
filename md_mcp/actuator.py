"""Read-only-memory-guided external Win32 actuator for Yu-Gi-Oh! Master Duel.

Zero memory writes, zero DLL injection:
- Reads live SelectionButton.viewPoints (exact Unity screen pixel quads) from memory.
- Maps Unity screen coordinates to DPI-aware Windows screen coordinates.
- Moves cursor via Win32 and verifies SelectorManager.currentPointedItem == target_button
  before issuing foreground SendInput clicks.
"""

from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .constants import (
    CMD_BITS,
    POS_DECK,
    POS_EMZ_LEFT,
    POS_EMZ_RIGHT,
    POS_FIELD,
    POS_HAND,
    POS_SZONE_START,
    pos_short_label,
)
from .i18n import available_languages, load_catalog, tr
from .il2cpp import OwnedContext, OwnedRef
from .reader import MasterDuelReader
from .state import DuelSnapshot, PendingPrompt, PromptOption
from .ui_tree import UIButtonInfo, UISnapshot, button_has, read_ui_snapshot_from_ctx

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    from ctypes import wintypes

    # Enable per-monitor DPI awareness so GetClientRect / SetCursorPos match Unity pixels 1:1
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class _INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]

        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_WHEEL = 0x0800
    _SW_RESTORE = 9


@dataclass
class ActionResult:
    ok: bool
    message: str
    prompt_kind: str = ""
    chosen_label: str = ""
    steps: List[str] = field(default_factory=list)
    snapshot: Optional[DuelSnapshot] = None
    advanced: bool = False  # verified a new prompt, not just a successful click

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "prompt_kind": self.prompt_kind,
            "chosen_label": self.chosen_label,
            "steps": self.steps,
        }


@dataclass
class UIActionResult:
    ok: bool
    message: str
    chosen_label: str = ""
    steps: List[str] = field(default_factory=list)
    ui_snapshot: Optional[UISnapshot] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "chosen_label": self.chosen_label,
            "steps": self.steps,
        }


def _vp_center(btn: Any) -> Optional[Tuple[float, float]]:
    """Compute center (unity_x, unity_y) of a RectSelectionItem/SelectionButton's viewPoints."""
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


def _extract_selection_button(obj: Any) -> Optional[OwnedRef]:
    """Unwrap ValueTuple<SelectionButton, GameObject> or ElementObjectManager into SelectionButton."""
    if not isinstance(obj, OwnedRef):
        return None
    cn = obj.class_name()
    if "Selection" in cn:
        return obj
    if "ValueTuple" in cn:
        for fn in ("Item1", "Item2"):
            v = obj.try_get(fn)
            if isinstance(v, OwnedRef) and "Selection" in v.class_name():
                return v
    for fn in ("button", "selectionButton", "selectionItem", "item"):
        v = obj.try_get(fn)
        if isinstance(v, OwnedRef) and "Selection" in v.class_name():
            return v
    return None


class Win32Controller:
    """Zero-dependency foreground Win32 input driver for masterduel.exe."""

    def find_window(self, pid: int) -> Optional[int]:
        if not IS_WINDOWS:
            return None
        matches: List[Tuple[int, int, str]] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd: int, _lparam: int) -> bool:
            wpid = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value == pid and _user32.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                _user32.GetWindowTextW(hwnd, buf, 256)
                crect = wintypes.RECT()
                _user32.GetClientRect(hwnd, ctypes.byref(crect))
                area = max(0, crect.right) * max(0, crect.bottom)
                matches.append((area, hwnd, buf.value))
            return True

        _user32.EnumWindows(_cb, 0)
        if not matches:
            return None
        for _, hwnd, title in matches:
            if title.strip().lower() == "masterduel":
                return hwnd
        matches.sort(reverse=True)
        return matches[0][1]

    def get_client_geometry(self, hwnd: int) -> Tuple[int, int, int, int]:
        """Return (origin_x, origin_y, width, height) in physical screen pixels."""
        crect = wintypes.RECT()
        pt0 = wintypes.POINT(0, 0)
        _user32.GetClientRect(hwnd, ctypes.byref(crect))
        _user32.ClientToScreen(hwnd, ctypes.byref(pt0))
        return int(pt0.x), int(pt0.y), int(crect.right), int(crect.bottom)

    def ensure_foreground(self, hwnd: int) -> bool:
        if not IS_WINDOWS:
            return False
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, _SW_RESTORE)
            time.sleep(0.15)
        fg = _user32.GetForegroundWindow()
        if fg == hwnd:
            return True
        _user32.SetForegroundWindow(hwnd)
        if _user32.GetForegroundWindow() == hwnd:
            time.sleep(0.08)
            return True
        # Fallback using AttachThreadInput when Windows restricts foreground steal
        fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_tid = _kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            _user32.BringWindowToTop(hwnd)
            _user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                _user32.AttachThreadInput(fg_tid, cur_tid, False)
        time.sleep(0.1)
        return _user32.GetForegroundWindow() == hwnd

    def input_available(self) -> bool:
        """False while Windows refuses cursor access (locked or disconnected desktop, sometimes a passing RDP glitch)."""
        return bool(_user32.GetCursorPos(ctypes.byref(wintypes.POINT())))

    def move_to(self, wx: int, wy: int) -> None:
        _user32.SetCursorPos(int(wx), int(wy))

    def left_click(self, hold_sec: float = 0.05) -> None:
        down = _INPUT(type=0, mi=_MOUSEINPUT(0, 0, 0, _MOUSEEVENTF_LEFTDOWN, 0, 0))
        up = _INPUT(type=0, mi=_MOUSEINPUT(0, 0, 0, _MOUSEEVENTF_LEFTUP, 0, 0))
        _user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
        time.sleep(hold_sec)
        _user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))

    def right_click(self, hold_sec: float = 0.05) -> None:
        down = _INPUT(type=0, mi=_MOUSEINPUT(0, 0, 0, _MOUSEEVENTF_RIGHTDOWN, 0, 0))
        up = _INPUT(type=0, mi=_MOUSEINPUT(0, 0, 0, _MOUSEEVENTF_RIGHTUP, 0, 0))
        _user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
        time.sleep(hold_sec)
        _user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))

    def wheel(self, wx: int, wy: int, delta: int, steps: int = 1, step_delay: float = 0.04) -> None:
        self.move_to(wx, wy)
        time.sleep(0.03)
        wheel_amount = (int(delta) * 120) & 0xFFFFFFFF
        n = max(1, int(steps))
        for i in range(n):
            inp = _INPUT(type=0, mi=_MOUSEINPUT(0, 0, wheel_amount, _MOUSEEVENTF_WHEEL, 0, 0))
            _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
            if i + 1 < n:
                time.sleep(step_delay)


_POSITIONS = ("atk", "def", "set")


def _build_place_aliases() -> Dict[str, Tuple[int, bool]]:
    """Accepted zone spellings -> (pos_id, is_mine): plain English plus the labels of every catalog."""
    plain = {f"M{i}": i for i in range(5)}
    plain.update({f"S{i}": POS_SZONE_START + i for i in range(5)})
    spellings: List[Tuple[str, Tuple[int, bool]]] = [
        ("EMZLEFT", (POS_EMZ_LEFT, True)),
        ("EMZL", (POS_EMZ_LEFT, True)),
        ("EMZRIGHT", (POS_EMZ_RIGHT, True)),
        ("EMZR", (POS_EMZ_RIGHT, True)),
    ]
    sides = [("{zone}", True), ("MY{zone}", True), ("OPP{zone}", False)]
    fields = ["FIELD", "FZ"]
    for lang in available_languages():
        zone = load_catalog(lang).get("zone", {})
        spellings += [(zone.get("emz_left", ""), (POS_EMZ_LEFT, True)), (zone.get("emz_right", ""), (POS_EMZ_RIGHT, True))]
        sides += [(zone.get("mine", ""), True), (zone.get("opponent", ""), False)]
        fields.append(zone.get("field", ""))
    for pattern, is_mine in sides:
        if "{zone}" in pattern:
            spellings += [(pattern.replace("{zone}", name), (pos, is_mine)) for name, pos in plain.items()]
            spellings += [(pattern.replace("{zone}", name), (POS_FIELD, is_mine)) for name in fields if name]
    aliases: Dict[str, Tuple[int, bool]] = {}
    ambiguous = set()
    for spelling, place in spellings:
        key = "".join(spelling.split()).upper()
        if key and aliases.setdefault(key, place) != place:
            ambiguous.add(key)
    return {key: place for key, place in aliases.items() if key not in ambiguous}


_PLACE_ALIASES = _build_place_aliases()


def normalize_place(place: str) -> Optional[Tuple[int, bool]]:
    """Turn 'm2' / '我M2' / 'opp M2' / 'EMZ左' into (pos_id, is_mine); None if malformed."""
    return _PLACE_ALIASES.get("".join(str(place).split()).upper())


def _option_place(option: PromptOption) -> Tuple[int, bool]:
    shared = option.pos_id in (POS_EMZ_LEFT, POS_EMZ_RIGHT)
    return option.pos_id, shared or bool(option.meta.get("is_mine", True))


def match_followup(
    prompt: PendingPrompt, place: Optional[Tuple[int, bool]], position: Optional[str]
) -> List[PromptOption]:
    """Options of a SELECT_PLACE / SELECT_STAND prompt that match the pre-given answer."""
    if prompt.kind == "SELECT_PLACE":
        return [o for o in prompt.options if place and _option_place(o) == place]
    out: List[PromptOption] = []
    for o in prompt.options:
        low = (o.match_text or o.label).lower()
        down = "里侧" in low or "face-down" in low or "facedown" in low
        if "守备" in low or "defense" in low or "def" in low.split():
            got = "set" if down else "def"
        elif "攻击" in low or "attack" in low or "atk" in low.split():
            got = "" if down else "atk"
        else:
            got = ""
        if got and got == position:
            out.append(o)
    return out


# Final clicks that may be repeated when the prompt never reacted. Coin / dice / pulldown entries toggle, so
# they are left out. List entries qualify only when a click submits them (no confirm button).
_RETRY_CLICKS = (
    "ListItem[", "ListDecide", "ListClose", "TimingListClose", "HUDCancel", "CancelTarget", "DecisionButton", "DecideConfirm(",
    "Place(", "Stand(", "Confirm(", "OkDialog", "InfoDialogOk", "SelectDecide", "SelStandDecide", "Cmd(", "Phase[",
)
_RETRY_AFTER_SEC = 1.2
_NO_INPUT_MSG = tr("act.no_input")


class MasterDuelActuator:
    """High-level pointer-verified duel action executor."""

    def __init__(self, reader: MasterDuelReader) -> None:
        self.reader = reader
        self.db = reader.db
        self.win = Win32Controller()
        self._picked_cids: set[int] = set()  # cards picked since the last command / activation
        self._last_click: Optional[Tuple[OwnedRef, str, float]] = None  # button, label, time

    # ------------------------------------------------------------------
    # Low-level memory + pointer-verified click helpers
    # ------------------------------------------------------------------

    def _ctx(self) -> OwnedContext:
        assert self.reader._ctx is not None
        return self.reader._ctx

    def _get_live_roots(self) -> Tuple[OwnedRef, OwnedRef, OwnedRef, OwnedRef]:
        """Begin a fresh memory snapshot and return (dc, worker, hud, duel_field)."""
        ctx = self._ctx()
        ctx.begin_snapshot()
        dc = ctx.get_class("YgomGame.Duel.DuelClient").try_get("instance")
        if not isinstance(dc, OwnedRef):
            raise RuntimeError(tr("act.no_duel_client"))
        worker = dc.try_get("effectWorker")
        hud = dc.try_get("duelHUD")
        gom = worker.try_get("goManager") if isinstance(worker, OwnedRef) else None
        df = gom.try_get("duelField") if isinstance(gom, OwnedRef) else None
        if not isinstance(worker, OwnedRef) or not isinstance(hud, OwnedRef) or not isinstance(df, OwnedRef):
            raise RuntimeError(tr("act.no_duel_ui"))
        return dc, worker, hud, df

    def _get_pointed_addr(self) -> int:
        ctx = self._ctx()
        ctx.begin_snapshot()
        sm = ctx.get_class("YgomSystem.UI.SelectorManager").try_get("instance")
        if not isinstance(sm, OwnedRef):
            return 0
        pointed = sm.try_get("currentPointedItem")
        return pointed.a if isinstance(pointed, OwnedRef) else 0

    def _unity_to_screen(self, hwnd: int, ux: float, uy: float) -> Tuple[int, int, int, int]:
        ox, oy, cw, ch = self.win.get_client_geometry(hwnd)
        wx = int(round(ox + ux))
        wy = int(round(oy + (ch - 1 - uy)))
        return wx, wy, cw, ch

    def _click_button(
        self,
        hwnd: int,
        btn: OwnedRef,
        label: str,
        steps: List[str],
        strict_hover: bool = True,
        post_wait: float = 0.25,
        button: str = "left",
    ) -> Tuple[bool, str]:
        """Move to btn.viewPoints center, verify SelectorManager.currentPointedItem, then click."""
        if not self.win.input_available():
            return False, _NO_INPUT_MSG
        _, _, cw, ch = self.win.get_client_geometry(hwnd)
        center = _vp_center(btn)
        # Brief wait if the button is currently sliding in via UI tween animation
        if center is None or not (0 <= center[0] <= cw and 0 <= center[1] <= ch):
            anim_deadline = time.monotonic() + 0.85
            while time.monotonic() < anim_deadline:
                time.sleep(0.08)
                try:
                    self._ctx().begin_snapshot()
                    c2 = _vp_center(btn)
                    if c2 is not None and 0 <= c2[0] <= cw and 0 <= c2[1] <= ch:
                        center = c2
                        break
                except Exception:
                    break

        if center is None:
            return False, tr("act.button_no_position", label=label)

        ux, uy = center
        wx, wy, cw, ch = self._unity_to_screen(hwnd, ux, uy)
        if not (0 <= ux <= cw and 0 <= uy <= ch):
            return False, tr("act.button_off_screen", label=label, ux=ux, uy=uy, cw=cw, ch=ch)

        self.win.ensure_foreground(hwnd)

        # Try exact center first, then tiny micro-offsets in case of edge raycast overlap
        # (0, 0) again at the end: a passing overlay may have covered the button the first time
        offsets = [(0, 0), (4, 0), (-4, 0), (0, -4), (0, 4), (0, 0)]
        matched = False
        pointed = 0
        used_xy = (wx, wy)
        follow_until = time.monotonic() + 1.5
        for dx, dy in offsets:
            tx, ty = wx + dx, wy + dy
            self.win.move_to(tx, ty)
            deadline = time.monotonic() + (0.28 if (dx, dy) == (0, 0) else 0.14)
            while time.monotonic() < deadline:
                time.sleep(0.04)
                pointed = self._get_pointed_addr()
                # Popups slide in: follow the button and only click once it has stopped moving
                now_c = _vp_center(btn)
                if now_c is not None and 0 <= now_c[0] <= cw and 0 <= now_c[1] <= ch:
                    nx, ny, _, _ = self._unity_to_screen(hwnd, *now_c)
                    if abs(nx - wx) > 2 or abs(ny - wy) > 2:
                        wx, wy = nx, ny
                        tx, ty = wx + dx, wy + dy
                        self.win.move_to(tx, ty)
                        deadline = min(time.monotonic() + 0.28, follow_until)
                        continue
                if pointed == btn.a:
                    matched = True
                    used_xy = (tx, ty)
                    break
            if matched:
                break

        if not matched and strict_hover:
            return (
                False,
                tr("act.hover_miss", label=label, a=hex(btn.a), pointed=hex(pointed) if pointed else 'None', wx=wx, wy=wy),
            )

        if button == "right":
            self.win.right_click()
            act_name = "rclick"
        else:
            self.win.left_click()
            act_name = "click"
        self._last_click = (btn, label, time.monotonic())
        steps.append(
            f"{act_name}[{label}]@{used_xy[0]},{used_xy[1]}(hover={'ok' if matched else 'unverified'})"
        )
        # Start watching at once after a final click, so that a closing prompt is seen even if an identical one follows
        if label.startswith(_RETRY_CLICKS) and not label.startswith(("ListItem[", "DecideConfirm(")):
            post_wait = min(post_wait, 0.05)
        if post_wait > 0:
            time.sleep(post_wait)
        return True, ""

    def _reclick_if_lost(self, hwnd: int, steps: List[str]) -> bool:
        """Repeat the last click if its button is still there. The caller has checked that the prompt never moved."""
        if self._last_click is None:
            return False
        btn, label, at = self._last_click
        if not label.startswith(_RETRY_CLICKS) or time.monotonic() - at < _RETRY_AFTER_SEC:
            return False
        _, worker, hud, _ = self._get_live_roots()
        csl = hud.try_get("cardSelectionList")
        # inputAvailable is always False, and a command stays "submitted", while a list or dialog is up:
        # both only say something about clicks made on the free board
        if label.startswith(("Cmd(", "Phase[")) and (
            not bool(worker.try_get("inputAvailable", False)) or self._command_submitted()
        ):
            return False
        # An empty selection could confirm a second, identical list; a ticked entry would be unticked
        if label.startswith("ListDecide(0)"):
            return False
        if label.startswith("ListItem[") and (
            not isinstance(csl, OwnedRef) or bool(csl.try_get("m_UseDecideButton", False))
        ):
            return False
        if label.startswith("List") and (not isinstance(csl, OwnedRef) or bool(csl.try_get("m_Closing", False))):
            return False
        if (
            bool(worker.try_get("inputBlockActivated", False))
            or not self.reader._component_is_active(btn)
            or not bool(btn.try_get("_interactable", True))
        ):
            return False
        # Strict hover: a button that has closed or is covered is never clicked
        n = len(steps)
        ok, _ = self._click_button(hwnd, btn, label, steps, post_wait=0.1)
        if ok:
            steps[n] = tr("act.reclick", step=steps[n])
        return ok

    def _right_click_cancel(self, hwnd: int, steps: List[str], label: str = "right_cancel") -> None:
        ox, oy, cw, ch = self.win.get_client_geometry(hwnd)
        self.win.ensure_foreground(hwnd)
        # Move to neutral upper-left area before right-clicking
        self.win.move_to(ox + int(cw * 0.18), oy + int(ch * 0.5))
        time.sleep(0.06)
        self.win.right_click()
        self._last_click = None
        steps.append(f"right_click[{label}]")
        time.sleep(0.25)

    def _find_zone_button(self, df: OwnedRef, is_mine: bool, pos_id: int) -> Optional[OwnedRef]:
        want_loc = 0 if is_mine else 1
        sil = df.try_get("selectionItemList")
        items = sil.as_list(64) if isinstance(sil, OwnedRef) else []
        for it in items:
            if not isinstance(it, OwnedRef):
                continue
            if it.try_get("location") == want_loc and it.try_get("position") == pos_id:
                blist_ref = it.try_get("item")
                blist = blist_ref.as_list(8) if isinstance(blist_ref, OwnedRef) else []
                for b in blist:
                    btn = _extract_selection_button(b)
                    if btn is not None and _vp_center(btn) is not None:
                        return btn
                if blist:
                    return _extract_selection_button(blist[0])
        return None

    def _find_hand_button(self, dc: OwnedRef, df: OwnedRef, slot_index: int) -> Optional[OwnedRef]:
        hcm = dc.try_get("handCardManager")
        nhl_ref = hcm.try_get("nearHandInfoList") if isinstance(hcm, OwnedRef) else None
        nhl = nhl_ref.as_list(64) if isinstance(nhl_ref, OwnedRef) else []
        if not (0 <= slot_index < len(nhl)):
            return None
        info = nhl[slot_index]
        view_idx = info.try_get("m_ViewIndex") if isinstance(info, OwnedRef) else None
        if not isinstance(view_idx, int):
            return None
        nhp = df.try_get("nearHandPlace")
        hitems_ref = nhp.try_get("selectionItems") if isinstance(nhp, OwnedRef) else None
        hitems = hitems_ref.as_list(64) if isinstance(hitems_ref, OwnedRef) else []
        if not (0 <= view_idx < len(hitems)):
            return None
        return _extract_selection_button(hitems[view_idx])

    def _find_card_button(
        self, dc: OwnedRef, df: OwnedRef, pos_id: int, slot_index: int, is_mine: bool
    ) -> Optional[OwnedRef]:
        if is_mine and pos_id == POS_HAND:
            return self._find_hand_button(dc, df, slot_index)
        return self._find_zone_button(df, is_mine=is_mine, pos_id=pos_id)

    def _wait_input_ready(self, timeout_sec: float = 4.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                _, worker, hud, _ = self._get_live_roots()
                cur_view = worker.try_get("currentViewType", 0)
                if cur_view in (26, 55, 56):
                    return
                draw_op = worker.try_get("drawOperation")
                if isinstance(draw_op, OwnedRef) and not bool(draw_op.try_get("finished", True)):
                    return
                csl = hud.try_get("cardSelectionList")
                if self.reader._is_csl_visible(csl):
                    return
                for dname in ("confirmDialog", "selectDialog", "okDialog", "infoDialog", "pullDownDialog", "diceDialog", "coinDialog"):
                    dobj = worker.try_get(dname)
                    if isinstance(dobj, OwnedRef) and bool(dobj.try_get("isShowing", False)):
                        return
                avail = bool(worker.try_get("inputAvailable", True))
                blocked = bool(worker.try_get("inputBlockActivated", False))
                busy_ref = worker.try_get("busyEffectList")
                busy_cnt = len(busy_ref.as_list(16)) if isinstance(busy_ref, OwnedRef) else 0
                if avail and not blocked and busy_cnt == 0:
                    return
            except Exception:
                return
            time.sleep(0.08)

    def _exit_field_viewing_if_needed(self, hwnd: int, steps: List[str]) -> None:
        """If a dialog or CardSelectionList is accidentally in fieldViewing mode, exit it."""
        try:
            _, worker, hud, _ = self._get_live_roots()
            fv = bool(worker.try_get("fieldViewing", False))
            csl = hud.try_get("cardSelectionList")
            csl_fv = isinstance(csl, OwnedRef) and bool(csl.try_get("m_FieldViewing", False))
            dlg_fv = False
            for dname in ("confirmDialog", "selectDialog", "okDialog", "infoDialog", "pullDownDialog", "diceDialog", "coinDialog"):
                dobj = worker.try_get(dname)
                if isinstance(dobj, OwnedRef) and bool(dobj.try_get("isShowing", False)) and bool(dobj.try_get("fieldViewing", False)):
                    dlg_fv = True
                    break
            if fv or csl_fv or dlg_fv:
                self._right_click_cancel(hwnd, steps, "exit_field_viewing")
                time.sleep(0.25)
        except Exception:
            pass

    def _exec_draw(self, hwnd: int, steps: List[str]) -> Tuple[bool, str]:
        """Trigger manual DrawOperation (SelectionButtonFullScreen) or fallback to Deck click."""
        dc, worker, _, df = self._get_live_roots()
        draw_op = worker.try_get("drawOperation")
        if isinstance(draw_op, OwnedRef) and not bool(draw_op.try_get("finished", True)):
            ss = draw_op.try_get("screenSelector")
            fs_btn: Optional[OwnedRef] = None
            if isinstance(ss, OwnedRef):
                items_ref = ss.try_get("items")
                items = items_ref.as_list(8) if isinstance(items_ref, OwnedRef) else []
                if items and isinstance(items[0], OwnedRef):
                    fs_btn = items[0]
            ox, oy, cw, ch = self.win.get_client_geometry(hwnd)
            cx, cy = ox + cw // 2, oy + ch // 2
            self.win.ensure_foreground(hwnd)
            self.win.move_to(cx, cy)
            matched = False
            if fs_btn is not None:
                deadline = time.monotonic() + 0.35
                while time.monotonic() < deadline:
                    time.sleep(0.05)
                    if self._get_pointed_addr() == fs_btn.a:
                        matched = True
                        break
            # Two clicks are needed: phase 1 draws, phase 6 puts the shown card in hand (else a 10 s game timeout)
            deadline = time.monotonic() + 6.0
            clicked: Dict[int, int] = {}
            last_click = 0.0
            while time.monotonic() < deadline:
                state = self._draw_wait_phase()
                if state is None:
                    return True, ""
                if state in (1, 6) and clicked.get(state, 0) < 3 and (
                    state not in clicked or time.monotonic() - last_click > 0.8
                ):
                    self.win.ensure_foreground(hwnd)
                    self.win.move_to(cx, cy)
                    self.win.left_click()
                    clicked[state] = clicked.get(state, 0) + 1
                    last_click = time.monotonic()
                    steps.append(f"click[DrawFullScreen:{state}]@{cx},{cy}(hover={'ok' if matched else 'unverified'})")
                time.sleep(0.05)
            return bool(clicked), "" if clicked else tr("act.draw_not_ready")

        btn = self._find_zone_button(df, is_mine=True, pos_id=POS_DECK)
        if btn is None:
            return False, tr("act.no_draw_button")
        return self._click_button(hwnd, btn, "DeckDraw", steps, post_wait=0.35)

    # ------------------------------------------------------------------
    # Per-prompt execution handlers
    # ------------------------------------------------------------------

    def _draw_wait_phase(self) -> Optional[int]:
        """DrawOperation.phase while it waits for a click, -1 while it animates, None once it is over."""
        _, worker, _, _ = self._get_live_roots()
        op = worker.try_get("drawOperation")
        if not isinstance(op, OwnedRef) or bool(op.try_get("finished", True)):
            return None
        step = op.try_get("step", 0)
        if not isinstance(step, int) or step > 4:
            return None
        if step < 4 or bool(op.try_get("isScreenOperated", False)):
            return -1
        phase = op.try_get("phase", -1)
        return phase if isinstance(phase, int) else -1

    def _command_submitted(self) -> bool:
        """True while a chosen card command awaits the engine; the main/battle board is still the old one."""
        _, worker, _, _ = self._get_live_roots()
        op = worker.try_get("commandOperation")
        return (
            isinstance(op, OwnedRef)
            and not bool(op.try_get("activate", False))
            and bool(op.try_get("decideCommand", False))
        )

    def _exec_phase_change(self, hwnd: int, target_phase: int, steps: List[str]) -> Tuple[bool, str]:
        _, worker, hud, _ = self._get_live_roots()
        ps = worker.try_get("phaseSelect")
        pbtn = ps.try_get("m_Button") if isinstance(ps, OwnedRef) else None
        if not isinstance(pbtn, OwnedRef):
            return False, tr("act.no_phase_button")

        ok, err = self._click_button(hwnd, pbtn, "PhaseSelect3D", steps, post_wait=0.05)
        open_err = err  # the window may still be open from an earlier attempt and cover this button

        # Wait for PhaseSelectWindow buttons to become visible in screen bounds
        ox, oy, cw, ch = self.win.get_client_geometry(hwnd)
        target_btn: Optional[OwnedRef] = None
        deadline = time.monotonic() + (2.0 if ok else 0.2)
        reclick_at = time.monotonic() + 1.0 if ok else float("inf")
        while time.monotonic() < deadline:
            _, _, hud, _ = self._get_live_roots()
            pw = hud.try_get("phaseWindow")
            # A closed window parks its buttons at the bottom edge, still on screen: check the window itself
            shown = isinstance(pw, OwnedRef) and self.reader._component_is_active(pw)
            bp_ref = pw.try_get("m_ButtonPhases") if shown else None
            bp_arr = bp_ref.as_array(8) if isinstance(bp_ref, OwnedRef) else []
            if 0 <= target_phase < len(bp_arr) and isinstance(bp_arr[target_phase], OwnedRef):
                cand = bp_arr[target_phase]
                c = _vp_center(cand)
                if c is not None and 0 < c[0] < cw and 0 < c[1] < ch:
                    target_btn = cand
                    break
            if time.monotonic() >= reclick_at:
                reclick_at = float("inf")
                if self._click_button(hwnd, pbtn, tr("act.reclick", step="PhaseSelect3D"), steps, post_wait=0.05)[0]:
                    deadline = time.monotonic() + 2.0
            time.sleep(0.08)

        if target_btn is None:
            return False, open_err or tr("act.phase_not_visible", target_phase=target_phase)

        return self._click_button(hwnd, target_btn, f"Phase[{target_phase}]", steps, post_wait=0.1)

    def _exec_card_command(self, hwnd: int, opt: PromptOption, steps: List[str], *, retry: bool = True) -> Tuple[bool, str]:
        cmd_bit_name = str(opt.meta.get("cmd_bit", ""))
        cmd_val = CMD_BITS.index(cmd_bit_name) if cmd_bit_name in CMD_BITS else -1
        is_mine = bool(opt.meta.get("is_mine", True))

        dc, worker, _, df = self._get_live_roots()

        # Close stale CardCommand popup if open for another card
        co = worker.try_get("commandOperation")
        cc = co.try_get("cardCommand") if isinstance(co, OwnedRef) else None
        if isinstance(cc, OwnedRef) and bool(cc.try_get("opening", False)):
            cc_pos = cc.try_get("cmdPosition")
            cc_idx = cc.try_get("cmdIndex")
            if not (cc_pos == opt.pos_id and (opt.pos_id != POS_HAND or cc_idx == opt.slot_index)):
                self._right_click_cancel(hwnd, steps, "close_stale_menu")
                dc, worker, _, df = self._get_live_roots()
                co = worker.try_get("commandOperation")
                cc = co.try_get("cardCommand") if isinstance(co, OwnedRef) else None

        # If menu is not already open for this card, click the card / zone first
        already_open = (
            isinstance(cc, OwnedRef)
            and bool(cc.try_get("opening", False))
            and cc.try_get("cmdPosition") == opt.pos_id
            and (opt.pos_id != POS_HAND or cc.try_get("cmdIndex") == opt.slot_index)
        )
        card_btn: Optional[OwnedRef] = None
        if not already_open:
            pos_id = POS_DECK if opt.action_type == "draw" else opt.pos_id
            btn = self._find_card_button(dc, df, pos_id=pos_id, slot_index=opt.slot_index, is_mine=is_mine)
            if btn is None:
                return False, tr("act.no_card_button", pos_id=pos_id, slot_index=opt.slot_index, is_mine=is_mine)
            ok, err = self._click_button(hwnd, btn, f"Card({opt.label})", steps, post_wait=0.05)
            if not ok:
                return False, err

            # Draw phase or direct single-action click may immediately advance without CardCommand popup
            if opt.action_type == "draw":
                return True, ""
            card_btn = btn

        # Wait for CardCommand popup to open (or state to transition into SELECT_LIST / SELECT_PLACE)
        cmd_btn: Optional[OwnedRef] = None
        deadline = time.monotonic() + 1.8
        reclick_at = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, worker, hud, _ = self._get_live_roots()
            co = worker.try_get("commandOperation")
            cc = co.try_get("cardCommand") if isinstance(co, OwnedRef) else None
            if isinstance(cc, OwnedRef) and bool(cc.try_get("opening", False)):
                cmax = cc.try_get("cmdMax", 0)
                cmax = cmax if isinstance(cmax, int) and cmax > 0 else 5
                btns_ref = cc.try_get("buttons")
                btns = btns_ref.as_array(8) if isinstance(btns_ref, OwnedRef) else []
                for cb in btns[:cmax]:
                    if not isinstance(cb, OwnedRef):
                        continue
                    if cb.try_get("command") == cmd_val:
                        cand = cb.try_get("button")
                        if isinstance(cand, OwnedRef) and _vp_center(cand) is not None:
                            cmd_btn = cand
                            break
                if cmd_btn is not None:
                    break
            # Check if clicking a pile (Extra/Grave/Removed) opened CardSelectionList directly
            csl = hud.try_get("cardSelectionList")
            if self.reader._is_csl_visible(csl):
                steps.append("opened_selection_list_directly")
                return True, ""
            if retry and card_btn is not None and time.monotonic() >= reclick_at:
                if (
                    not (isinstance(cc, OwnedRef) and bool(cc.try_get("opening", False)))
                    and bool(worker.try_get("inputAvailable", False))
                    and self._click_button(hwnd, card_btn, tr("act.reclick", step=f"Card({opt.label})"), steps, post_wait=0.05)[0]
                ):
                    deadline = time.monotonic() + 1.8
                card_btn = None
            time.sleep(0.08)

        if cmd_btn is None:
            return False, tr("act.no_command_button", cmd_bit_name=cmd_bit_name)

        return self._click_button(hwnd, cmd_btn, f"Cmd({cmd_bit_name})", steps, post_wait=0.1)

    def _exec_select_place(self, hwnd: int, opt: PromptOption, steps: List[str]) -> Tuple[bool, str]:
        _, _, _, df = self._get_live_roots()
        is_mine = bool(opt.meta.get("is_mine", True))
        btn = self._find_zone_button(df, is_mine=is_mine, pos_id=opt.pos_id)
        if btn is None:
            return False, tr("act.no_zone_button", pos_id=opt.pos_id, is_mine=is_mine)
        return self._click_button(hwnd, btn, f"Place({opt.label})", steps, post_wait=0.1)

    def _exec_select_stand(self, hwnd: int, opt: PromptOption, steps: List[str]) -> Tuple[bool, str]:
        _, worker, _, _ = self._get_live_roots()
        stand_op = worker.try_get("selectStandOperation")
        cce = stand_op.try_get("cardCommandEx") if isinstance(stand_op, OwnedRef) else None
        if not isinstance(cce, OwnedRef) or not bool(cce.try_get("opening", False)):
            return False, tr("act.position_dialog_closed")
        bi = int(opt.meta.get("stand_btn_idx", opt.index))
        btns_ref = cce.try_get("buttons")
        btns = btns_ref.as_array(8) if isinstance(btns_ref, OwnedRef) else []
        if not (0 <= bi < len(btns)) or not isinstance(btns[bi], OwnedRef):
            return False, tr("act.position_out_of_range", bi=bi)
        btn = btns[bi].try_get("button")
        if not isinstance(btn, OwnedRef):
            return False, tr("act.position_invalid", bi=bi)
        return self._click_button(hwnd, btn, f"Stand({opt.label})", steps, post_wait=0.1)

    def _exec_select_target_one(self, hwnd: int, opt: PromptOption, steps: List[str], *, retry: bool = True) -> Tuple[bool, str]:
        dc, worker, hud, df = self._get_live_roots()
        if opt.action_type == "cancel":
            cbtn = hud.try_get("cancelButton")
            if isinstance(cbtn, OwnedRef) and _vp_center(cbtn) is not None:
                return self._click_button(hwnd, cbtn, "CancelTarget", steps, post_wait=0.3)
            self._right_click_cancel(hwnd, steps, "cancel_target")
            return True, ""

        if opt.action_type == "confirm":
            dbtn = hud.try_get("decisionButton")
            if isinstance(dbtn, OwnedRef):
                c = _vp_center(dbtn)
                _, _, cw, ch = self.win.get_client_geometry(hwnd)
                if c is not None and 0 < c[0] < cw and 0 < c[1] < ch:
                    return self._click_button(hwnd, dbtn, "DecisionButton", steps, strict_hover=False, post_wait=0.1)
            return False, tr("act.confirm_unavailable")

        is_mine = bool(opt.meta.get("is_mine", True))
        # Close stale DecideOperation popup if already open for a different card
        dop = worker.try_get("decideOperation")
        dcc = dop.try_get("cardCommand") if isinstance(dop, OwnedRef) else None
        if isinstance(dcc, OwnedRef) and bool(dcc.try_get("opening", False)):
            dpos = dop.try_get("position")
            didx = dop.try_get("index")
            if not (dpos == opt.pos_id and (opt.pos_id != POS_HAND or didx == opt.slot_index)):
                self._right_click_cancel(hwnd, steps, "close_stale_decide")
                dc, worker, hud, df = self._get_live_roots()
                dop = worker.try_get("decideOperation")
                dcc = dop.try_get("cardCommand") if isinstance(dop, OwnedRef) else None

        already_open = (
            isinstance(dcc, OwnedRef)
            and bool(dcc.try_get("opening", False))
            and dop.try_get("position") == opt.pos_id
            and (opt.pos_id != POS_HAND or dop.try_get("index") == opt.slot_index)
        )
        target_btn: Optional[OwnedRef] = None
        if not already_open:
            btn = self._find_card_button(dc, df, pos_id=opt.pos_id, slot_index=opt.slot_index, is_mine=is_mine)
            if btn is None:
                return False, tr("act.no_target_button", pos_id=opt.pos_id, slot_index=opt.slot_index, is_mine=is_mine)
            ok, err = self._click_button(hwnd, btn, f"Target({opt.label})", steps, post_wait=0.05)
            if not ok:
                return False, err
            target_btn = btn

        # Wait briefly for DecideOperation.cardCommand popup ("确认" cmd=12) and click it!
        confirm_btn: Optional[OwnedRef] = None
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, worker, _, _ = self._get_live_roots()
            dop = worker.try_get("decideOperation")
            dcc = dop.try_get("cardCommand") if isinstance(dop, OwnedRef) else None
            if isinstance(dcc, OwnedRef) and bool(dcc.try_get("opening", False)):
                cmax = dcc.try_get("cmdMax", 1)
                cmax = cmax if isinstance(cmax, int) and cmax > 0 else 1
                btns_ref = dcc.try_get("buttons")
                btns = btns_ref.as_array(8) if isinstance(btns_ref, OwnedRef) else []
                for cb in btns[:cmax]:
                    if not isinstance(cb, OwnedRef):
                        continue
                    cand = cb.try_get("button")
                    if isinstance(cand, OwnedRef) and _vp_center(cand) is not None:
                        confirm_btn = cand
                        break
                if confirm_btn is not None:
                    break
            # Stop waiting if selection already moved on (act left 8/9)
            cur_act = worker.try_get("currentActType", 0)
            if cur_act not in (8, 9):
                break
            # The popup always follows a click on a target, so none at all means the click was lost
            if retry and target_btn is not None and time.monotonic() > deadline - 0.2:
                if (
                    not (isinstance(dcc, OwnedRef) and bool(dcc.try_get("opening", False)))
                    and not bool(worker.try_get("inputBlockActivated", False))
                    and self._click_button(hwnd, target_btn, tr("act.reclick", step=f"Target({opt.label})"), steps, post_wait=0.05)[0]
                ):
                    deadline = time.monotonic() + 1.0
                target_btn = None
            time.sleep(0.06)

        if confirm_btn is not None:
            ok, err = self._click_button(hwnd, confirm_btn, f"DecideConfirm({opt.label})", steps, post_wait=0.35)
            if not ok:
                return False, err
            # A lost confirm would silently drop this card from a multi-card selection
            for _ in range(20):
                _, worker, _, _ = self._get_live_roots()
                dop = worker.try_get("decideOperation")
                dcc = dop.try_get("cardCommand") if isinstance(dop, OwnedRef) else None
                if (
                    not isinstance(dcc, OwnedRef)
                    or not bool(dcc.try_get("opening", False))
                    or dop.try_get("position") != opt.pos_id
                    or worker.try_get("currentActType", 0) not in (8, 9)
                ):
                    break
                if retry and self._reclick_if_lost(hwnd, steps):
                    break
                time.sleep(0.08)
        return True, ""

    def _has_more_decide_targets(self, exclude_uids: set[int]) -> bool:
        """Return True if any unselected card in Engine.uidBases still has the Decide command bit."""
        try:
            ctx = self._ctx()
            eng = ctx.get_class("YgomGame.Duel.Engine").try_get("s_instance")
            work, _ = self.reader._get_engine_work(eng)
            ed = work.try_get("currentEngineData") if isinstance(work, OwnedRef) else None
            ub = ed.try_get("uidBases") if isinstance(ed, OwnedRef) else None
            if not isinstance(ub, OwnedRef):
                return False
            cn = ub.class_name()
            if "[" in cn:
                u_items = ub.as_array(400)
            elif "List" in cn:
                u_items = ub.as_list(400)
            else:
                u_items = list(ub.as_dict(400).values())
            decide_mask = 1 << 12  # CMD_BITS[12] == "Decide"
            for u in u_items:
                if not isinstance(u, OwnedRef):
                    continue
                wuid = u.try_get("wUid", 0)
                if not isinstance(wuid, int) or wuid <= 0 or wuid in exclude_uids:
                    continue
                ncom = u.try_get("nCom", 0)
                if isinstance(ncom, int) and (ncom & decide_mask):
                    return True
        except Exception:
            return False
        return False

    def _exec_select_target(
        self, hwnd: int, prompt: PendingPrompt, chosen_indices: List[int], steps: List[str], *, retry: bool = True
    ) -> Tuple[bool, str]:
        selected_uids: set[int] = set()
        selected_targets = 0
        for opt_idx in chosen_indices:
            if not (0 <= opt_idx < len(prompt.options)):
                return False, tr("act.target_out_of_range", opt_idx=opt_idx, options_count=len(prompt.options) - 1)
            opt = prompt.options[opt_idx]
            ok, err = self._exec_select_target_one(hwnd, opt, steps, retry=retry)
            if not ok:
                return False, err
            if opt.action_type in ("cancel", "confirm"):
                return True, ""
            selected_targets += 1
            if opt.uid > 0:
                selected_uids.add(opt.uid)

        # Auto-click hud.decisionButton only when max_select is reached and not in a ritualDialog
        # where additional materials can still be chosen.
        max_sel = prompt.max_select if isinstance(prompt.max_select, int) and prompt.max_select > 0 else 1
        if selected_targets < max_sel:
            return True, ""

        time.sleep(0.1)
        _, worker, hud, _ = self._get_live_roots()
        if worker.try_get("currentActType", 0) not in (8, 9):
            return True, ""

        is_ritual = bool(prompt.raw_data.get("ritual_max"))
        rd = worker.try_get("ritualDialog")
        rd_showing = isinstance(rd, OwnedRef) and bool(rd.try_get("isShowing", False))
        rd_remain = rd.try_get("remainNum", 0) if rd_showing else 0
        if not isinstance(rd_remain, int):
            rd_remain = 0

        if (is_ritual or rd_showing) and (rd_remain > 0 or self._has_more_decide_targets(selected_uids)):
            steps.append("skip_auto_decision(ritual_can_select_more)")
            return True, ""

        dbtn = hud.try_get("decisionButton")
        if isinstance(dbtn, OwnedRef):
            c = _vp_center(dbtn)
            _, _, cw, ch = self.win.get_client_geometry(hwnd)
            if c is not None and 0 < c[0] < cw and 0 < c[1] < ch and bool(dbtn.try_get("_interactable", False)):
                self._click_button(hwnd, dbtn, "DecisionButton", steps, strict_hover=False, post_wait=0.3)
        return True, ""

    def _read_item_table_from_gsv(self, gsv: Any) -> Dict[int, OwnedRef]:
        if not isinstance(gsv, OwnedRef):
            return {}
        tbl = gsv.try_get("m_ItemDataIndexTable")
        if not isinstance(tbl, OwnedRef):
            return {}
        cnt = tbl.try_get("_count", 0)
        entries_ref = tbl.try_get("_entries")
        entries = entries_ref.as_array(cnt) if isinstance(entries_ref, OwnedRef) and isinstance(cnt, int) else []
        out: Dict[int, OwnedRef] = {}
        for e in entries:
            if not isinstance(e, OwnedRef):
                continue
            hc = e.try_get("hashCode")
            if not isinstance(hc, int) or hc < 0:
                continue
            btn = e.try_get("key")
            idx = e.try_get("value")
            if isinstance(btn, OwnedRef) and isinstance(idx, int) and idx >= 0:
                out[idx] = btn
        return out

    def _is_csl_vertical(self, csl: OwnedRef, prompt: Optional[PendingPrompt] = None) -> bool:
        if prompt is not None and bool(prompt.raw_data.get("is_vertical", False)):
            return True
        for fn in ("isVerticalScroll", "m_IsVerticalScroll", "m_IsVertical"):
            v = csl.try_get(fn)
            if isinstance(v, bool) and v:
                return True
        return False

    def _read_list_item_table(self, csl: OwnedRef, prefer_vertical: bool = False) -> Dict[int, OwnedRef]:
        """Return {ui_data_index: SelectionButton} for currently instantiated list items."""
        order = ("m_GsvV", "m_Gsv") if prefer_vertical else ("m_Gsv", "m_GsvV")
        for gname in order:
            out = self._read_item_table_from_gsv(csl.try_get(gname))
            if out:
                return out
        return {}

    def _read_client_lang(self) -> str:
        try:
            ctx = self._ctx()
            cw_cls = ctx.get_class("YgomSystem.Utility.ClientWork")
            sd = cw_cls.try_get("s_data")
            if not isinstance(sd, OwnedRef):
                return ""
            pers = sd.as_dict(200).get("Persistence")
            if isinstance(pers, OwnedRef):
                sysd = pers.as_dict(30).get("System")
                if isinstance(sysd, OwnedRef):
                    lang = sysd.as_dict(50).get("lang")
                    if isinstance(lang, str):
                        return lang
        except Exception:
            pass
        return ""

    def _resolve_declare_search_text(self, query: str) -> Tuple[str, str]:
        """Resolve search text for CardDeclare input (translate CN -> EN when game UI is non-Chinese)."""
        q = (query or "").strip()
        if not q:
            return "", ""
        if q.isascii() and not q.isdigit():
            return q, ""
        lang = self._read_client_lang()
        is_zh = lang.lower().startswith("zh")
        if is_zh and not q.isdigit():
            return q, f"search_lang({lang})"
        try:
            matches = self.db.search(q, limit=1)
            if matches and matches[0].cid > 0:
                cid = matches[0].cid
                if is_zh:
                    name = self.db.name_in("zh", cid) or matches[0].name
                    return name, f"resolve_cid[{q}->{name}]"
                en_fn = getattr(self.db, "en_name_by_cid", None)
                if callable(en_fn):
                    en_name = en_fn(cid)
                    if isinstance(en_name, str) and en_name.strip():
                        clean_en = en_name.strip()
                        return clean_en, f"translate_search[{q}->{clean_en}](lang={lang or 'en'})"
        except Exception:
            pass
        return q, ""

    def _find_csl_input_button(self, csl: OwnedRef, inp: OwnedRef) -> Optional[OwnedRef]:
        if _vp_center(inp) is not None:
            return inp
        for fn in (
            "m_InputButtonCache",
            "m_SelectionButton",
            "selectionButton",
            "m_Button",
            "button",
            "selectionItem",
            "item",
        ):
            cand = inp.try_get(fn)
            if isinstance(cand, OwnedRef) and _vp_center(cand) is not None:
                return cand
        for fn in ("m_InputButton", "m_SearchButton", "m_InputFieldButton"):
            cand = csl.try_get(fn)
            if isinstance(cand, OwnedRef) and _vp_center(cand) is not None:
                return cand
        return None

    def _map_engine_to_ui_list_index(self, csl: OwnedRef, engine_idx: int) -> int:
        gdl_ref = csl.try_get("m_GroupedDataList")
        gdl = gdl_ref.as_list(128) if isinstance(gdl_ref, OwnedRef) else []
        for i, gd in enumerate(gdl):
            if not isinstance(gd, OwnedRef):
                continue
            if gd.try_get("listIndexForEngine") == engine_idx:
                di = gd.try_get("dataindex")
                return di if isinstance(di, int) else i
        return engine_idx

    def _list_item_ticked(self, ui_idx: int) -> Optional[bool]:
        """Whether an entry is ticked; None if the list has closed or does not use a confirm button."""
        _, worker, hud, _ = self._get_live_roots()
        csl = hud.try_get("cardSelectionList")
        # With nothing ticked a compact list does not count as visible; view 56 (list input) covers that
        if (
            not isinstance(csl, OwnedRef)
            or bool(csl.try_get("m_Closing", False))
            or not (worker.try_get("currentViewType", 0) == 56 or self.reader._is_csl_visible(csl))
            or not bool(csl.try_get("m_UseDecideButton", False))
        ):
            return None
        sel = csl.try_get("m_SelectedList")
        return ui_idx in (sel.as_list(64) if isinstance(sel, OwnedRef) else [])

    def _exec_select_list(
        self,
        hwnd: int,
        prompt: PendingPrompt,
        chosen_indices: List[int],
        cancel: bool,
        steps: List[str],
        search_text: Optional[str] = None,
        *, retry: bool = True,
    ) -> Tuple[bool, str]:
        _, _, hud, _ = self._get_live_roots()
        csl = hud.try_get("cardSelectionList")
        if not isinstance(csl, OwnedRef):
            return False, tr("act.no_card_list")

        if cancel:
            close_btn = csl.try_get("m_CloseButton")
            if isinstance(close_btn, OwnedRef) and _vp_center(close_btn) is not None:
                return self._click_button(hwnd, close_btn, "ListClose", steps, post_wait=0.1)
            self._right_click_cancel(hwnd, steps, "list_cancel")
            return True, ""

        _, _, cw, ch = self.win.get_client_geometry(hwnd)
        search_q = (search_text or "").strip()

        # min_select == 0 (SelUpTo): explicit empty selection -> directly click DecideButton
        if not search_q and len(chosen_indices) == 0 and prompt.min_select == 0:
            for bname in ("m_DecideButton", "m_DecisionButton"):
                dbtn = csl.try_get(bname)
                if isinstance(dbtn, OwnedRef):
                    c = _vp_center(dbtn)
                    if c is not None and 0 < c[0] < cw and 0 < c[1] < ch:
                        return self._click_button(hwnd, dbtn, "ListDecide(0)", steps, post_wait=0.35)
            return False, tr("act.list_confirm_failed")

        # CardDeclare search input (m_InputFiled)
        refreshed_targets: Optional[List[Tuple[int, str]]] = None
        if search_q:
            inp = csl.try_get("m_InputFiled")
            if not isinstance(inp, OwnedRef):
                inp = csl.try_get("m_InputField")
            if not isinstance(inp, OwnedRef):
                return False, tr("act.list_no_search")

            effective_text, lang_note = self._resolve_declare_search_text(search_q)
            if lang_note:
                steps.append(lang_note)

            # Note: csl.m_InputCancelButton is a full-screen SelectionButtonUntouchable overlay (do NOT click it!).
            # Click the actual InputFieldWidget button, then clear with CTRL+A + BACKSPACE and type search text.
            inp_btn = self._find_csl_input_button(csl, inp) if isinstance(csl, OwnedRef) and isinstance(inp, OwnedRef) else None
            if inp_btn is None:
                return False, tr("act.declare_no_input")

            ok_inp, err_inp = self._click_button(
                hwnd, inp_btn, "DeclareInput", steps, strict_hover=False, post_wait=0.25
            )
            if not ok_inp:
                return False, err_inp

            # Verify TMP_InputField actually entered edit mode (m_AllowInput==True); retry click once if needed
            _, _, hud_chk, _ = self._get_live_roots()
            csl_chk = hud_chk.try_get("cardSelectionList") if isinstance(hud_chk, OwnedRef) else None
            inp_chk = csl_chk.try_any("m_InputFiled", "m_InputField", default=None) if isinstance(csl_chk, OwnedRef) else None
            tmp_chk = inp_chk.try_get("m_TMPInputFieldCache") if isinstance(inp_chk, OwnedRef) else None
            if isinstance(tmp_chk, OwnedRef) and not bool(tmp_chk.try_get("m_AllowInput", False)):
                inp_btn2 = self._find_csl_input_button(csl_chk, inp_chk)
                if inp_btn2 is not None:
                    self._click_button(hwnd, inp_btn2, "DeclareInputRetry", steps, strict_hover=False, post_wait=0.25)

            from .screen import send_custom_input

            send_custom_input(hwnd, "key", key="CTRL+A", post_wait_ms=80, ensure_fg=True)
            send_custom_input(hwnd, "key", key="BACKSPACE", post_wait_ms=80, ensure_fg=True)
            send_custom_input(hwnd, "type_text", text=effective_text, post_wait_ms=150, ensure_fg=True)
            send_custom_input(hwnd, "key", key="ENTER", post_wait_ms=550, ensure_fg=True)
            steps.append(f"declare_search[{effective_text}]")

            # Wait up to ~2.5s for 10,000+ card DB filter results to populate
            refreshed_targets = []
            for _ in range(20):
                _, _, hud, _ = self._get_live_roots()
                csl = hud.try_get("cardSelectionList")
                if not isinstance(csl, OwnedRef):
                    break
                is_vert_now = self._is_csl_vertical(csl, prompt)
                gdl_ref = csl.try_get("m_GroupedDataList")
                gdl = gdl_ref.as_list(60) if isinstance(gdl_ref, OwnedRef) else []
                if gdl:
                    for gi, gd in enumerate(gdl):
                        if not isinstance(gd, OwnedRef):
                            continue
                        di = gd.try_get("dataindex", gi)
                        di = di if isinstance(di, int) else gi
                        cid = gd.try_get("cardid", 0)
                        lbl = self.db.name_by_cid(cid) if isinstance(cid, int) and cid > 0 else tr("prompt.item", number=di)
                        refreshed_targets.append((di, lbl))
                    break
                tbl_now = self._read_list_item_table(csl, prefer_vertical=is_vert_now)
                if tbl_now:
                    refreshed_targets = [(k, tr("act.filter_result", number=i)) for i, k in enumerate(sorted(tbl_now.keys()))]
                    break
                time.sleep(0.12)

            if not refreshed_targets:
                return False, tr("act.declare_no_match", effective_text=effective_text)
            if not chosen_indices:
                chosen_indices = [0]

        def _safe_x_bounds(csl_obj: OwnedRef) -> Tuple[float, float]:
            al = _vp_center(csl_obj.try_get("m_ArrowLeft"))
            ar = _vp_center(csl_obj.try_get("m_ArrowRight"))
            if al is not None and ar is not None and 0 < al[0] < ar[0] < cw:
                return al[0], ar[0]
            return cw * 0.22, cw * 0.78

        for opt_idx in chosen_indices:
            _, _, hud, _ = self._get_live_roots()
            csl = hud.try_get("cardSelectionList")
            if not isinstance(csl, OwnedRef):
                return False, tr("act.list_closed")

            if refreshed_targets is not None:
                if not (0 <= opt_idx < len(refreshed_targets)):
                    return False, tr(
                        "act.filter_out_of_range",
                        opt_idx=opt_idx,
                        refreshed_targets_count=len(refreshed_targets) - 1,
                    )
                ui_idx, item_label = refreshed_targets[opt_idx]
            else:
                if not (0 <= opt_idx < len(prompt.options)):
                    return False, tr("act.list_out_of_range", opt_idx=opt_idx, options_count=len(prompt.options) - 1)
                opt = prompt.options[opt_idx]
                item_label = opt.label
                if "ui_idx" in opt.meta and isinstance(opt.meta["ui_idx"], int):
                    ui_idx = opt.meta["ui_idx"]
                else:
                    ui_idx = self._map_engine_to_ui_list_index(csl, opt.index)

            # Skip if already selected
            sel_ref = csl.try_get("m_SelectedList")
            sel_list = sel_ref.as_list(64) if isinstance(sel_ref, OwnedRef) else []
            if ui_idx in sel_list:
                steps.append(f"list_item[{ui_idx}]_already_selected")
                continue

            is_vertical = self._is_csl_vertical(csl, prompt)
            # Locate item button; scroll horizontally via arrows or vertically via mouse wheel
            target_btn: Optional[OwnedRef] = None
            prev_scroll_sig: Optional[Tuple[Any, ...]] = None
            stalled_scrolls = 0
            for _ in range(24):
                _, _, hud, _ = self._get_live_roots()
                csl = hud.try_get("cardSelectionList")
                if not isinstance(csl, OwnedRef):
                    break
                table = self._read_list_item_table(csl, prefer_vertical=is_vertical)
                cand = table.get(ui_idx)
                c = _vp_center(cand) if cand is not None else None

                if is_vertical:
                    min_y, max_y = ch * 0.16, ch * 0.84
                    if cand is not None and c is not None and 0 < c[0] < cw and min_y <= c[1] <= max_y:
                        last_y = c[1]
                        settled_btn = cand
                        for _w in range(8):
                            time.sleep(0.07)
                            _, _, hud2, _ = self._get_live_roots()
                            csl2 = hud2.try_get("cardSelectionList")
                            cand2 = (
                                self._read_list_item_table(csl2, prefer_vertical=True).get(ui_idx)
                                if isinstance(csl2, OwnedRef)
                                else None
                            )
                            c2 = _vp_center(cand2) if cand2 is not None else None
                            if cand2 is not None and c2 is not None:
                                settled_btn = cand2
                                if abs(c2[1] - last_y) < 2.0:
                                    last_y = c2[1]
                                    break
                                last_y = c2[1]
                        if min_y <= last_y <= max_y:
                            target_btn = settled_btn
                            break
                        continue

                    cur_scroll_sig = tuple(
                        (k, int(round(vc[0])), int(round(vc[1])))
                        for k, b in sorted(table.items())
                        if (vc := _vp_center(b)) is not None
                    )
                    if prev_scroll_sig is not None and cur_scroll_sig == prev_scroll_sig:
                        stalled_scrolls += 1
                        if stalled_scrolls >= 2:
                            if cand is not None and _vp_center(cand) is not None:
                                target_btn = cand
                            break
                    else:
                        stalled_scrolls = 0
                    prev_scroll_sig = cur_scroll_sig

                    if c is not None:
                        # Unity y increases upward: y < min_y means below viewport -> scroll down (negative wheel)
                        wheel_delta = -4 if c[1] < min_y else 4
                    else:
                        vis_indices = [
                            k
                            for k, b in table.items()
                            if (vc := _vp_center(b)) is not None and min_y <= vc[1] <= max_y
                        ]
                        if not vis_indices:
                            vis_indices = list(table.keys())
                        if not vis_indices or ui_idx > max(vis_indices):
                            wheel_delta = -5
                        elif ui_idx < min(vis_indices):
                            wheel_delta = 5
                        else:
                            wheel_delta = -3

                    vis_pts = [vc for b in table.values() if (vc := _vp_center(b)) is not None and 0 < vc[0] < cw and min_y <= vc[1] <= max_y]
                    if vis_pts:
                        su_x = sum(p[0] for p in vis_pts) / len(vis_pts)
                        su_y = sum(p[1] for p in vis_pts) / len(vis_pts)
                    else:
                        su_x, su_y = cw * 0.5, ch * 0.5
                    wx, wy, _, _ = self._unity_to_screen(hwnd, su_x, su_y)
                    self.win.ensure_foreground(hwnd)
                    self.win.wheel(wx, wy, delta=wheel_delta, steps=2)
                    steps.append(f"list_vscroll(delta={wheel_delta})")
                    time.sleep(0.28)
                    continue

                left_safe, right_safe = _safe_x_bounds(csl)
                if cand is not None and c is not None and left_safe <= c[0] <= right_safe and 0 < c[1] < ch:
                    # Item is already in the visible viewport: wait for scroll inertia to settle, do NOT re-click arrows!
                    last_x = c[0]
                    settled_btn = cand
                    for _w in range(10):
                        time.sleep(0.08)
                        _, _, hud2, _ = self._get_live_roots()
                        csl2 = hud2.try_get("cardSelectionList")
                        cand2 = self._read_list_item_table(csl2).get(ui_idx) if isinstance(csl2, OwnedRef) else None
                        c2 = _vp_center(cand2) if cand2 is not None else None
                        if cand2 is not None and c2 is not None:
                            settled_btn = cand2
                            if abs(c2[0] - last_x) < 2.0:
                                last_x = c2[0]
                                break
                            last_x = c2[0]
                    if left_safe <= last_x <= right_safe:
                        target_btn = settled_btn
                        break
                    # If inertia carried it just past bounds, re-evaluate on next loop iteration
                    continue

                # Detect scroll stall (reached left/right end of ScrollRect)
                cur_scroll_sig = tuple(
                    (k, int(round(vc[0])))
                    for k, b in sorted(table.items())
                    if (vc := _vp_center(b)) is not None
                )
                if prev_scroll_sig is not None and cur_scroll_sig == prev_scroll_sig:
                    stalled_scrolls += 1
                    if stalled_scrolls >= 2:
                        if cand is not None and _vp_center(cand) is not None:
                            target_btn = cand
                        break
                else:
                    stalled_scrolls = 0
                prev_scroll_sig = cur_scroll_sig

                # One wheel notch moves the strip by ~2.56% of the viewport width; cards are ~7.7% apart
                shown = {k: vc for k, b in table.items() if (vc := _vp_center(b)) is not None}
                if not shown:
                    break
                near = min(shown, key=lambda k: abs(k - ui_idx))
                gap = c[0] - cw * 0.5 if c is not None else shown[near][0] - cw * 0.5 + (ui_idx - near) * cw * 0.077
                notches = max(1, min(60, round(abs(gap) / (cw * 0.0256))))
                wx, wy, _, _ = self._unity_to_screen(hwnd, (left_safe + right_safe) / 2, shown[near][1])
                self.win.ensure_foreground(hwnd)
                self.win.wheel(wx, wy, delta=-1 if gap > 0 else 1, steps=notches, step_delay=0.02)
                steps.append(f"list_hscroll({notches if gap > 0 else -notches})")
                time.sleep(0.25)

            if target_btn is None:
                return False, tr("act.list_item_not_found", ui_idx=ui_idx, item_label=item_label)

            ok, err = self._click_button(hwnd, target_btn, f"ListItem[{ui_idx}:{item_label}]", steps, post_wait=0.3)
            if not ok:
                return False, err
            # Every entry must be ticked before confirming, else a shorter selection could be submitted
            state = self._list_item_ticked(ui_idx)
            if state is False:
                time.sleep(0.4)
                state = self._list_item_ticked(ui_idx)
            if state is False:
                if not retry:
                    return False, tr("act.list_item_not_ticked", item_label=item_label)
                ok, err = self._click_button(
                    hwnd, target_btn, tr("act.reclick", step=f"ListItem[{ui_idx}:{item_label}]"), steps, post_wait=0.5
                )
                if not ok:
                    return False, err
                if self._list_item_ticked(ui_idx) is False:
                    return False, tr("act.list_item_not_ticked", item_label=item_label)

        # Click m_DecideButton or m_DecisionButton if the list uses a confirm button and is still awaiting decision
        time.sleep(0.15)
        _, _, hud, _ = self._get_live_roots()
        csl = hud.try_get("cardSelectionList")
        if isinstance(csl, OwnedRef) and not bool(csl.try_get("m_Closing", False)):
            use_decide = bool(csl.try_get("m_UseDecideButton", False))
            sel_ref = csl.try_get("m_SelectedList")
            sel_list = sel_ref.as_list(64) if isinstance(sel_ref, OwnedRef) else []
            for bname in ("m_DecideButton", "m_DecisionButton"):
                dbtn = csl.try_get(bname)
                if use_decide and (sel_list or prompt.min_select == 0) and isinstance(dbtn, OwnedRef):
                    c = _vp_center(dbtn)
                    if (
                        c is not None
                        and 0 < c[0] < cw
                        and 0 < c[1] < ch
                        and bool(dbtn.try_get("_interactable", False))
                        and self.reader._component_is_active(dbtn)
                    ):
                        ok, err = self._click_button(hwnd, dbtn, "ListDecide", steps, post_wait=0.1)
                        if not ok:
                            return False, err
                        break

        return True, ""

    def _find_dialog_confirm_buttons(
        self, dlg: OwnedRef
    ) -> Tuple[Optional[OwnedRef], Optional[OwnedRef]]:
        """Return (left_no_btn, right_yes_btn) for DuelConfirmDialog."""
        right_btn = dlg.try_get("rightButton")
        right_btn = right_btn if isinstance(right_btn, OwnedRef) else None
        left_btn: Optional[OwnedRef] = None
        sel = dlg.try_get("selector")
        items = sel.try_get("items").as_list(16) if isinstance(sel, OwnedRef) and isinstance(sel.try_get("items"), OwnedRef) else []
        candidates: List[Tuple[float, OwnedRef]] = []
        for it in items:
            btn = _extract_selection_button(it)
            if btn is None:
                continue
            c = _vp_center(btn)
            if c is None:
                continue
            if right_btn is not None and btn.a == right_btn.a:
                continue
            candidates.append((c[0], btn))
        if candidates:
            candidates.sort(key=lambda pair: pair[0])
            left_btn = candidates[0][1]
        return left_btn, right_btn

    def _extract_dialog_decide_button(self, dlg: OwnedRef) -> Optional[OwnedRef]:
        for fn in ("decideButton", "okButton", "m_DecideButton", "m_OkButton"):
            btn = dlg.try_get(fn)
            if isinstance(btn, OwnedRef):
                return btn
        return None

    def _collect_dialog_selector_buttons(
        self, dlg: OwnedRef, exclude_addrs: set[int], prefer_scroll: bool = False
    ) -> List[Tuple[Tuple[float, float], OwnedRef]]:
        sel = dlg.try_get("scrollSelector") if prefer_scroll else dlg.try_get("selector")
        if not isinstance(sel, OwnedRef):
            sel = dlg.try_get("selector") if prefer_scroll else dlg.try_get("scrollSelector")
        items = (
            sel.try_get("items").as_list(64)
            if isinstance(sel, OwnedRef) and isinstance(sel.try_get("items"), OwnedRef)
            else []
        )
        pairs: List[Tuple[Tuple[int, float], Tuple[float, float], OwnedRef]] = []
        for it in items:
            btn = _extract_selection_button(it)
            if btn is None or "SelectionButton" not in btn.class_name() or btn.a in exclude_addrs:
                continue
            c = _vp_center(btn)
            if c is not None:
                pairs.append(((-int(round(c[1] / 25.0)), c[0]), c, btn))
        pairs.sort(key=lambda p: p[0])
        return [(p[1], p[2]) for p in pairs]

    def _read_btn_text_hint(self, obj: OwnedRef) -> str:
        for fn in ("text", "m_Text", "label", "title", "message"):
            v = obj.try_get(fn)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, OwnedRef):
                t = v.try_any("m_text", "text", default="")
                if isinstance(t, str) and t.strip():
                    return t.strip()
        try:
            from .ui_tree import collect_go_texts, go_from_component
            go = go_from_component(obj.c, obj)
            if go:
                txts = collect_go_texts(obj.c, go, max_depth=3, max_texts=3)
                if txts:
                    return " ".join(txts).strip()
        except Exception:
            pass
        return ""

    def _exec_pulldown_dialog(
        self, hwnd: int, chosen_opts: List[PromptOption], steps: List[str], all_opts: Optional[List[PromptOption]] = None
    ) -> Tuple[bool, str]:
        all_low = {(o.match_text or o.label or "").strip().lower() for o in (all_opts or chosen_opts)}
        _, _, cw, ch = self.win.get_client_geometry(hwnd)
        # PullDownScroll visible mask sits in ~38%..72% of viewport height;
        # items outside this band are clipped by the ScrollRect mask.
        min_y, max_y = ch * 0.38, ch * 0.72

        for opt in chosen_opts:
            raw_idx = int(opt.meta.get("raw_idx", opt.index))
            want_lbl = (opt.label or "").strip()
            want_low = (opt.match_text or want_lbl).lower()
            clicked_ok = False
            prev_sig: Optional[Tuple[Any, ...]] = None
            stalled = 0
            scroll_dir = -4  # Start scrolling down (negative wheel)

            for _step in range(18):
                _, worker, _, _ = self._get_live_roots()
                pdd = worker.try_get("pullDownDialog")
                if not isinstance(pdd, OwnedRef) or not bool(pdd.try_get("isShowing", False)):
                    clicked_ok = True
                    break
                dbtn = self._extract_dialog_decide_button(pdd)
                exclude_addrs = {dbtn.a} if isinstance(dbtn, OwnedRef) else set()

                # Collect visible scroll buttons first (used for both matching and wheel center)
                sel_btns = self._collect_dialog_selector_buttons(pdd, exclude_addrs, prefer_scroll=True)
                cand: Optional[OwnedRef] = None

                # 1. Match by child TMP_Text label (exact first, then substring) — works reliably on virtualized PullDownScroll
                if want_low and sel_btns:
                    for _c, b in sel_btns:
                        txt = self._read_btn_text_hint(b).lower()
                        if txt and txt == want_low:
                            cand = b
                            break
                    if cand is None:
                        for _c, b in sel_btns:
                            txt = self._read_btn_text_hint(b).lower()
                            if txt and txt not in all_low and (want_low in txt or txt in want_low):
                                cand = b
                                break

                # 2. Check virtualized InfinityScrollView table if present
                if cand is None:
                    for gname in ("m_Gsv", "gsv", "scrollView", "m_ScrollView", "isv"):
                        tbl = self._read_item_table_from_gsv(pdd.try_get(gname))
                        if tbl and raw_idx in tbl:
                            cand = tbl[raw_idx]
                            break

                # 3. Check selectionList / itemList entries directly (only when non-virtualized)
                if cand is None and not want_low:
                    for lname in ("selectionList", "itemList", "buttonList"):
                        slist = pdd.try_get(lname)
                        if not isinstance(slist, OwnedRef):
                            continue
                        pitems = slist.as_list(64) if "List" in slist.class_name() else slist.as_array(64)
                        if 0 <= raw_idx < len(pitems):
                            b = _extract_selection_button(pitems[raw_idx])
                            if b is not None and b.a not in exclude_addrs:
                                cand = b
                                break

                # 4. Fallback to dataIndex or sorted position only if no label match was possible
                if cand is None and sel_btns:
                    for _c, b in sel_btns:
                        didx = b.try_any("dataIndex", "dataindex", "m_Index", default=None)
                        if isinstance(didx, int) and didx == raw_idx:
                            cand = b
                            break
                    if cand is None and not want_low and 0 <= raw_idx < len(sel_btns):
                        cand = sel_btns[raw_idx][1]

                c = _vp_center(cand) if cand is not None else None
                in_band = (cand is not None and c is not None and 0 < c[0] < cw and min_y <= c[1] <= max_y)
                if in_band or (_step >= 17 and cand is not None and c is not None and 0 < c[0] < cw and 0 < c[1] < ch):
                    ok, err = self._click_button(
                        hwnd,
                        cand,
                        f"pullDownDialog[{raw_idx}:{want_lbl}]",
                        steps,
                        strict_hover=(_step < 17),
                        post_wait=0.22,
                    )
                    if ok:
                        clicked_ok = True
                        break
                    # Hover missed (still clipped by ScrollRect mask) -> keep scrolling!

                # Determine wheel direction & scroll center
                cur_sig = tuple(
                    (self._read_btn_text_hint(b), int(round(pt[1])))
                    for pt, b in sel_btns
                )
                if prev_sig is not None and cur_sig == prev_sig:
                    stalled += 1
                    if stalled >= 2:
                        scroll_dir = -scroll_dir
                        stalled = 0
                else:
                    stalled = 0
                prev_sig = cur_sig

                if c is not None:
                    wheel_delta = -3 if c[1] < ch * 0.5 else 3
                else:
                    wheel_delta = scroll_dir

                vis_pts = [pt for pt, _ in sel_btns if 0 < pt[0] < cw and min_y <= pt[1] <= max_y]
                if vis_pts:
                    su_x = sum(p[0] for p in vis_pts) / len(vis_pts)
                    su_y = sum(p[1] for p in vis_pts) / len(vis_pts)
                else:
                    su_x, su_y = cw * 0.5, ch * 0.5
                wx, wy, _, _ = self._unity_to_screen(hwnd, su_x, su_y)
                self.win.ensure_foreground(hwnd)
                self.win.wheel(wx, wy, delta=wheel_delta, steps=2)
                steps.append(f"pulldown_scroll(delta={wheel_delta})")
                time.sleep(0.24)

            if not clicked_ok:
                return False, tr("act.pulldown_failed", raw_idx=raw_idx, want_lbl=want_lbl)

        # Click decideButton / okButton if still showing and interactable
        time.sleep(0.12)
        _, worker, _, _ = self._get_live_roots()
        pdd = worker.try_get("pullDownDialog")
        if isinstance(pdd, OwnedRef) and bool(pdd.try_get("isShowing", False)):
            dbtn = self._extract_dialog_decide_button(pdd)
            if isinstance(dbtn, OwnedRef):
                c = _vp_center(dbtn)
                if c is not None and 0 < c[0] < cw and 0 < c[1] < ch and bool(dbtn.try_get("_interactable", True)):
                    return self._click_button(hwnd, dbtn, "pullDownDialogDecide", steps, strict_hover=False, post_wait=0.35)
        return True, ""

    def _exec_coin_or_dice_dialog(
        self, hwnd: int, dname: str, chosen_opts: List[PromptOption], steps: List[str]
    ) -> Tuple[bool, str]:
        _, _, cw, ch = self.win.get_client_geometry(hwnd)
        list_fields = (
            ("coinList", "coins", "buttons", "buttonList", "m_CoinList")
            if dname == "coinDialog"
            else ("diceList", "dices", "buttons", "buttonList", "m_DiceList")
        )

        for opt in chosen_opts:
            raw_idx = int(opt.meta.get("raw_idx", opt.index))
            _, worker, _, _ = self._get_live_roots()
            gdlg = worker.try_get(dname)
            if not isinstance(gdlg, OwnedRef) or not bool(gdlg.try_get("isShowing", False)):
                return True, ""
            dbtn = self._extract_dialog_decide_button(gdlg)
            exclude_addrs = {dbtn.a} if isinstance(dbtn, OwnedRef) else set()

            cand_btns: List[OwnedRef] = []
            for lname in list_fields:
                lref = gdlg.try_get(lname)
                if not isinstance(lref, OwnedRef):
                    continue
                entries = lref.as_list(24) if "List" in lref.class_name() else lref.as_array(24)
                for entry in entries:
                    btn = _extract_selection_button(entry)
                    if btn is not None and btn.a not in exclude_addrs and _vp_center(btn) is not None:
                        cand_btns.append(btn)
                if cand_btns:
                    break

            if not cand_btns:
                sel_btns = self._collect_dialog_selector_buttons(gdlg, exclude_addrs, prefer_scroll=False)
                cand_btns = [b for _, b in sel_btns]

            if not (0 <= raw_idx < len(cand_btns)):
                return False, tr("act.dialog_item_not_found", dname=dname, raw_idx=raw_idx, cand_btns_count=len(cand_btns))
            ok, err = self._click_button(
                hwnd, cand_btns[raw_idx], f"{dname}[{raw_idx}]", steps, strict_hover=False, post_wait=0.25
            )
            if not ok:
                return False, err

        time.sleep(0.12)
        _, worker, _, _ = self._get_live_roots()
        gdlg = worker.try_get(dname)
        if isinstance(gdlg, OwnedRef) and bool(gdlg.try_get("isShowing", False)):
            dbtn = self._extract_dialog_decide_button(gdlg)
            if isinstance(dbtn, OwnedRef):
                c = _vp_center(dbtn)
                if c is not None and 0 < c[0] < cw and 0 < c[1] < ch and bool(dbtn.try_get("_interactable", True)):
                    return self._click_button(hwnd, dbtn, f"{dname}Decide", steps, strict_hover=False, post_wait=0.35)
        return True, ""

    def _exec_dialog(
        self,
        hwnd: int,
        opt: PromptOption,
        steps: List[str],
        opts: Optional[List[PromptOption]] = None,
        prompt: Optional[PendingPrompt] = None,
    ) -> Tuple[bool, str]:
        chosen_opts = list(opts) if opts else [opt]
        primary = chosen_opts[0]
        _, worker, _, _ = self._get_live_roots()

        # 1. Confirm / YesNo Dialog
        cdlg = worker.try_get("confirmDialog")
        if isinstance(cdlg, OwnedRef) and bool(cdlg.try_get("isShowing", False)):
            left_btn, right_btn = self._find_dialog_confirm_buttons(cdlg)
            # In reader.py: index 0 = right (Yes/Confirm), index 1 = left (No/Cancel)
            want_yes = primary.index == 0 and primary.action_type != "pass"
            target = right_btn if want_yes else left_btn
            if target is not None and _vp_center(target) is not None:
                return self._click_button(
                    hwnd, target, f"Confirm({'Yes' if want_yes else 'No'})", steps, post_wait=0.35
                )
            if not want_yes:
                self._right_click_cancel(hwnd, steps, "confirm_no_fallback")
                return True, ""
            return False, tr("act.no_confirm_button")

        # 2. Ok Dialog
        odlg = worker.try_get("okDialog")
        if isinstance(odlg, OwnedRef) and bool(odlg.try_get("isShowing", False)):
            for bname in ("okButton", "button", "decideButton"):
                btn = _extract_selection_button(odlg.try_get(bname))
                if btn is not None and _vp_center(btn) is not None:
                    return self._click_button(hwnd, btn, "OkDialog", steps, post_wait=0.35)
            sel = odlg.try_get("selector")
            items = sel.try_get("items").as_list(8) if isinstance(sel, OwnedRef) and isinstance(sel.try_get("items"), OwnedRef) else []
            for it in items:
                btn = _extract_selection_button(it)
                if btn is not None and _vp_center(btn) is not None:
                    return self._click_button(hwnd, btn, "OkDialog", steps, post_wait=0.35)
            return False, tr("act.no_ok_button")

        # 3. Info Dialog
        idlg = worker.try_get("infoDialog")
        if isinstance(idlg, OwnedRef) and bool(idlg.try_get("isShowing", False)):
            for bname in ("okButton", "button", "decideButton", "closeButton"):
                btn = _extract_selection_button(idlg.try_get(bname))
                if btn is not None and _vp_center(btn) is not None:
                    return self._click_button(hwnd, btn, "InfoDialogOk", steps, post_wait=0.35)
            sel = idlg.try_get("selector")
            items = sel.try_get("items").as_list(8) if isinstance(sel, OwnedRef) and isinstance(sel.try_get("items"), OwnedRef) else []
            for it in items:
                btn = _extract_selection_button(it)
                if btn is not None and _vp_center(btn) is not None:
                    return self._click_button(hwnd, btn, "InfoDialogOk", steps, post_wait=0.35)
            return False, tr("act.no_info_button")

        # 4. Select Dialog (multi-choice effect tabs + decideButton)
        sdlg = worker.try_get("selectDialog")
        if isinstance(sdlg, OwnedRef) and bool(sdlg.try_get("isShowing", False)):
            raw_idx = int(primary.meta.get("raw_idx", primary.index))
            dbtn = sdlg.try_get("decideButton")
            dbtn_a = dbtn.a if isinstance(dbtn, OwnedRef) else 0
            # Extract actual SelectionButton tabs from selector.items (excluding decideButton and RectSelectionItem scrollbox),
            # sorted top-to-bottom, left-to-right so index strictly matches tabList/infoList order!
            sel = sdlg.try_get("selector")
            items = sel.try_get("items").as_list(24) if isinstance(sel, OwnedRef) and isinstance(sel.try_get("items"), OwnedRef) else []
            tab_pairs: List[Tuple[Tuple[int, float], OwnedRef]] = []
            for it in items:
                if not isinstance(it, OwnedRef):
                    continue
                if "SelectionButton" not in it.class_name():
                    continue
                if it.a == dbtn_a:
                    continue
                c = _vp_center(it)
                if c is None:
                    continue
                tab_pairs.append(((-int(round(c[1] / 40.0)), c[0]), it))
            tab_pairs.sort(key=lambda p: p[0])
            tab_btns = [p[1] for p in tab_pairs]
            if not (0 <= raw_idx < len(tab_btns)):
                return False, tr("act.no_select_tab", raw_idx=raw_idx, tab_btns_count=len(tab_btns))
            ok, err = self._click_button(hwnd, tab_btns[raw_idx], f"SelectTab[{raw_idx}]", steps, post_wait=0.25)
            if not ok:
                return False, err
            if isinstance(dbtn, OwnedRef) and _vp_center(dbtn) is not None:
                return self._click_button(hwnd, dbtn, "SelectDecide", steps, post_wait=0.35)
            return True, ""

        # 5. PullDown Dialog (SelType / SelAttr / SelNum) with scroll + multi-select
        pdd = worker.try_get("pullDownDialog")
        if isinstance(pdd, OwnedRef) and bool(pdd.try_get("isShowing", False)):
            return self._exec_pulldown_dialog(hwnd, chosen_opts, steps, prompt.options if prompt else None)

        # 6. Coin / Dice Dialogs with multi-select
        for dname in ("coinDialog", "diceDialog"):
            gdlg = worker.try_get(dname)
            if isinstance(gdlg, OwnedRef) and bool(gdlg.try_get("isShowing", False)):
                return self._exec_coin_or_dice_dialog(hwnd, dname, chosen_opts, steps)

        # 7. SelStand Dialog / SelectStandOperation branch
        is_selstand = (
            (prompt is not None and (prompt.dialog_type == "SelStand" or prompt.raw_data.get("dialog_kind") == "selstand"))
            or primary.action_type == "position"
        )
        if is_selstand:
            stand_op = worker.try_get("selectStandOperation")
            cce = stand_op.try_get("cardCommandEx") if isinstance(stand_op, OwnedRef) else None
            if isinstance(cce, OwnedRef) and bool(cce.try_get("opening", False)):
                return self._exec_select_stand(hwnd, primary, steps)
            for sd_name in ("selectStandDialog", "standDialog", "battlePositionDialog"):
                sd = worker.try_get(sd_name)
                if not isinstance(sd, OwnedRef) or not bool(sd.try_get("isShowing", True)):
                    continue
                raw_idx = int(primary.meta.get("stand_btn_idx", primary.meta.get("raw_idx", primary.index)))
                dbtn = self._extract_dialog_decide_button(sd)
                exclude_addrs = {dbtn.a} if isinstance(dbtn, OwnedRef) else set()
                named_btns: List[OwnedRef] = []
                for bfn in ("attackButton", "defenseButton", "faceDownDefenseButton", "atkButton", "defButton", "setButton"):
                    b = _extract_selection_button(sd.try_get(bfn))
                    if b is not None and b.a not in exclude_addrs and _vp_center(b) is not None:
                        named_btns.append(b)
                if not named_btns:
                    for lfn in ("buttons", "buttonList"):
                        lref = sd.try_get(lfn)
                        if not isinstance(lref, OwnedRef):
                            continue
                        arr = lref.as_list(8) if "List" in lref.class_name() else lref.as_array(8)
                        for entry in arr:
                            b = _extract_selection_button(entry)
                            if b is not None and b.a not in exclude_addrs and _vp_center(b) is not None:
                                named_btns.append(b)
                        if named_btns:
                            break
                if not named_btns:
                    sel_btns = self._collect_dialog_selector_buttons(sd, exclude_addrs, prefer_scroll=False)
                    named_btns = [b for _, b in sel_btns]
                if 0 <= raw_idx < len(named_btns):
                    ok, err = self._click_button(
                        hwnd, named_btns[raw_idx], f"SelStand[{raw_idx}:{primary.label}]", steps, post_wait=0.3
                    )
                    if not ok:
                        return False, err
                    if isinstance(dbtn, OwnedRef) and _vp_center(dbtn) is not None and bool(dbtn.try_get("_interactable", True)):
                        return self._click_button(hwnd, dbtn, "SelStandDecide", steps, strict_hover=False, post_wait=0.35)
                    return True, ""

        return False, tr("act.no_dialog")

    def _exec_timing_or_chain(
        self, hwnd: int, prompt: PendingPrompt, opt: PromptOption, steps: List[str]
    ) -> Tuple[bool, str]:
        _, worker, hud, _ = self._get_live_roots()
        cdlg = worker.try_get("confirmDialog")
        cdlg_showing = isinstance(cdlg, OwnedRef) and bool(cdlg.try_get("isShowing", False))
        csl = hud.try_get("cardSelectionList")
        csl_visible = self.reader._is_csl_visible(csl)

        if opt.action_type == "pass":
            if cdlg_showing:
                return self._exec_dialog(hwnd, opt, steps)
            if isinstance(csl, OwnedRef) and csl_visible:
                cbtn = csl.try_get("m_CloseButton")
                if isinstance(cbtn, OwnedRef) and _vp_center(cbtn) is not None:
                    return self._click_button(hwnd, cbtn, "TimingListClose", steps, post_wait=0.3)
            cancel_btn = hud.try_get("cancelButton")
            if isinstance(cancel_btn, OwnedRef):
                c = _vp_center(cancel_btn)
                _, _, cw, ch = self.win.get_client_geometry(hwnd)
                if c is not None and 0 < c[0] < cw and 0 < c[1] < ch:
                    return self._click_button(hwnd, cancel_btn, "HUDCancel", steps, post_wait=0.3)
            self._right_click_cancel(hwnd, steps, "timing_pass")
            return True, ""

        # Activating / summoning during timing window
        if cdlg_showing:
            # First click "Yes" on confirmDialog; if multiple cards exist it opens a list/card menu next
            return self._exec_dialog(hwnd, PromptOption(index=0, action_type="dialog", label=tr("act.yes")), steps)
        if csl_visible and isinstance(csl, OwnedRef):
            # Prefer matching by uid via listIndexForEngine -> currentListData.itemUids; fallback to cardid
            lst_uids: List[Any] = []
            try:
                eng = self._ctx().get_class("YgomGame.Duel.Engine").try_get("s_instance")
                work, _ = self.reader._get_engine_work(eng)
                lst_data = work.try_get("currentListData") if isinstance(work, OwnedRef) else None
                if isinstance(lst_data, OwnedRef):
                    imax = lst_data.try_get("itemMax", 0)
                    cap = min(imax, 128) if isinstance(imax, int) and imax > 0 else 64
                    uids_ref = lst_data.try_get("itemUids")
                    if isinstance(uids_ref, OwnedRef):
                        lst_uids = uids_ref.as_array(cap)
            except Exception:
                lst_uids = []

            gdl_ref = csl.try_get("m_GroupedDataList")
            gdl = gdl_ref.as_list(64) if isinstance(gdl_ref, OwnedRef) else []
            matched_pair: Optional[Tuple[int, int]] = None
            if opt.uid > 0 and lst_uids:
                for gi, gd in enumerate(gdl):
                    if not isinstance(gd, OwnedRef):
                        continue
                    eng_i = gd.try_get("listIndexForEngine", -1)
                    if isinstance(eng_i, int) and 0 <= eng_i < len(lst_uids) and lst_uids[eng_i] == opt.uid:
                        di = gd.try_get("dataindex", gi)
                        di = di if isinstance(di, int) else gi
                        matched_pair = (di, eng_i)
                        break
            if matched_pair is None and opt.cid > 0:
                for gi, gd in enumerate(gdl):
                    if isinstance(gd, OwnedRef) and gd.try_get("cardid") == opt.cid:
                        di = gd.try_get("dataindex", gi)
                        di = di if isinstance(di, int) else gi
                        eng_i = gd.try_get("listIndexForEngine", -1)
                        eng_i = eng_i if isinstance(eng_i, int) else -1
                        matched_pair = (di, eng_i)
                        break
            if matched_pair is not None:
                di, eng_i = matched_pair
                fake_prompt = PendingPrompt(
                    signature=prompt.signature,
                    kind="SELECT_LIST",
                    act_type=prompt.act_type,
                    act_type_name=prompt.act_type_name,
                    summary=prompt.summary,
                    options=[
                        PromptOption(
                            index=0,
                            action_type="select",
                            label=opt.label,
                            cid=opt.cid,
                            uid=opt.uid,
                            meta={"ui_idx": di, "eng_idx": eng_i},
                        )
                    ],
                )
                return self._exec_select_list(hwnd, fake_prompt, [0], False, steps)
        # Default: direct card click + CardCommand menu
        return self._exec_card_command(hwnd, opt, steps)

    def set_chain_mode(self, mode: str) -> ActionResult:
        """Switch the duel chain confirmation toggle (auto / on / off) if interactive."""
        if not IS_WINDOWS:
            return ActionResult(ok=False, message=tr("act.windows_only_native"))
        # Verified live on YgomGame.Duel.ActivateConfirmToggle:
        #   0 -> autoIconImage, 1 -> offIconImage, 2 -> onIconImage
        target_map = {"auto": 0, "off": 1, "on": 2}
        key = mode.strip().lower()
        if key not in target_map:
            return ActionResult(ok=False, message=tr("act.bad_mode", mode=mode))
        want = target_map[key]

        ok, err = self.reader.ensure_connected()
        if not ok or self.reader._pid is None:
            return ActionResult(ok=False, message=err or tr("act.not_connected"))
        hwnd = self.win.find_window(self.reader._pid)
        if not hwnd:
            return ActionResult(ok=False, message=tr("act.no_visible_window"))

        steps: List[str] = []
        mode_names = {0: "AUTO", 1: "OFF", 2: "ON"}
        for _ in range(4):
            try:
                _, _, hud, _ = self._get_live_roots()
            except RuntimeError as exc:
                return ActionResult(ok=False, message=str(exc), steps=steps)
            at = hud.try_get("activateToggle")
            if not isinstance(at, OwnedRef):
                return ActionResult(ok=False, message=tr("act.no_chain_toggle"))
            cur = at.try_get("buttonMode", 0)
            if cur == want:
                return ActionResult(
                    ok=True,
                    message=tr("act.chain_mode_already", mode_names=mode_names[want]),
                    chosen_label=mode_names[want],
                    steps=steps,
                )
            btn = at.try_get("button")
            if not isinstance(btn, OwnedRef):
                return ActionResult(ok=False, message=tr("act.chain_toggle_unavailable"))
            if not bool(btn.try_get("_interactable", False)):
                return ActionResult(
                    ok=False,
                    message=tr("act.chain_toggle_not_clickable"),
                    steps=steps,
                )
            c_ok, c_err = self._click_button(hwnd, btn, f"ChainToggle({mode_names.get(cur, cur)})", steps, post_wait=0.3)
            if not c_ok:
                return ActionResult(ok=False, message=c_err, steps=steps)

        return ActionResult(ok=False, message=tr("act.chain_mode_failed"), steps=steps)

    # ------------------------------------------------------------------
    # Public entrypoint
    # ------------------------------------------------------------------

    def execute_with_followups(
        self,
        place: Optional[str] = None,
        position: Optional[str] = None,
        timeout_sec: float = 12.0,
        **kwargs: Any,
    ) -> ActionResult:
        """execute(), then answer the zone / battle position prompts of the same card with pre-given choices.

        Each answer is used at most once. Anything unexpected (other prompt, other card, choice not
        offered) ends the sequence and hands the current prompt back to the caller unanswered.
        """
        zone = None
        if place:
            zone = normalize_place(place)
            if zone is None:
                return ActionResult(ok=False, message=tr("act.bad_place", place=place))
            place = pos_short_label(*zone)
        if position and position not in _POSITIONS:
            return ActionResult(ok=False, message=tr("act.bad_position", position=position))
        if not place and not position:
            return self.execute(timeout_sec=timeout_sec, **kwargs)

        kwargs["wait_next"] = True
        deadline = time.monotonic() + 60.0  # each step gets timeout_sec, the whole call about a minute
        res = self.execute(timeout_sec=timeout_sec, **kwargs)
        if not res.ok:
            return res
        # Includes earlier picks: a ritual monster is picked first, then its materials, then placed
        cids = set(self._picked_cids)
        labels, steps, note = [res.chosen_label], list(res.steps), ""
        left = {k: v for k, v in (("SELECT_PLACE", place), ("SELECT_STAND", position)) if v}
        while left:
            pr = res.snapshot.prompt if res.snapshot is not None and res.snapshot.needs_action else None
            if pr is None or pr.kind not in left:
                break
            if not pr.trigger_cid or pr.trigger_cid not in cids:
                note = tr("act.preset_other_card", summary=pr.summary)
                break
            found = match_followup(pr, zone, position)
            if len(found) != 1:
                note = tr("act.preset_not_offered", left=left[pr.kind])
                break
            cids = {pr.trigger_cid}
            del left[pr.kind]
            res = self.execute(
                index=found[0].index,
                timeout_sec=max(2.0, min(timeout_sec, deadline - time.monotonic())),
                expect_signature=pr.signature,
            )
            labels.append(res.chosen_label or found[0].label)
            steps += res.steps
            if not res.ok:
                note = tr("act.stopped_here")
                break
        if left and not note:
            note = tr("act.preset_unused") + ", ".join(left.values())
        res.chosen_label = " → ".join(x for x in labels if x)
        res.steps = steps
        if note:
            res.message += tr("act.note", note=note)
        return res

    def execute(
        self,
        index: Optional[int] = None,
        indices: Optional[List[int]] = None,
        cancel: bool = False,
        wait_next: bool = True,
        timeout_sec: float = 12.0,
        search_text: Optional[str] = None,
        expect_signature: str = "",
        sequence_check: Optional[Callable[[DuelSnapshot], str]] = None,
    ) -> ActionResult:
        if not IS_WINDOWS:
            return ActionResult(ok=False, message=tr("act.act_windows_only"))

        ok, err = self.reader.ensure_connected()
        if not ok or self.reader._pid is None:
            return ActionResult(ok=False, message=err or tr("act.not_connected"))

        hwnd = self.win.find_window(self.reader._pid)
        if not hwnd:
            return ActionResult(ok=False, message=tr("act.no_visible_window"))

        if not self.win.input_available():
            return ActionResult(ok=False, message=_NO_INPUT_MSG, snapshot=self.reader.read_snapshot())

        self._wait_input_ready(timeout_sec=3.0)
        snap = self.reader.read_snapshot()
        if not snap.in_duel:
            return ActionResult(ok=False, message=tr("act.not_in_duel"), snapshot=snap)
        if snap.duel_over and (snap.prompt is None or snap.prompt.kind != "DUEL_END"):
            return ActionResult(ok=False, message=tr("act.duel_over"), snapshot=snap)
        if snap.prompt is None:
            return ActionResult(ok=False, message=tr("act.nothing_pending"), snapshot=snap)

        prompt = snap.prompt
        before_sig = prompt.signature
        if expect_signature and before_sig != expect_signature:
            return ActionResult(ok=False, message=tr("act.prompt_changed"), prompt_kind=prompt.kind, snapshot=snap)
        if sequence_check is not None:
            reason = sequence_check(snap)
            if reason:
                return ActionResult(ok=False, message=reason, snapshot=snap)
        picked = indices if indices is not None else ([index] if index is not None else [])
        cids = {prompt.options[i].cid for i in picked if 0 <= i < len(prompt.options)} - {0}
        if cids and prompt.kind in ("IDLE", "BATTLE", "CHECK_TIMING", "CHECK_CHAIN", "SUMMON_CHANCE"):
            self._picked_cids = cids
        else:
            self._picked_cids |= cids
        steps: List[str] = []
        chosen_label = ""
        self._last_click = None
        self._exit_field_viewing_if_needed(hwnd, steps)

        try:
            if prompt.kind == "SELECT_LIST":
                search_q = (search_text or "").strip() or None
                if cancel or index == -1:
                    chosen_label = tr("act.label_cancel_list")
                    act_ok, act_err = self._exec_select_list(hwnd, prompt, [], True, steps)
                else:
                    chosen = list(indices) if indices is not None else ([index] if index is not None else [])
                    allow_empty = (indices is not None and len(indices) == 0 and prompt.min_select == 0)
                    if not chosen and not allow_empty and not search_q:
                        return ActionResult(
                            ok=False,
                            message=tr("act.list_needs_index"),
                            prompt_kind=prompt.kind,
                            snapshot=snap,
                        )
                    if search_q:
                        chosen_label = tr("act.label_declare", search_q=search_q) + (f" #{chosen}" if chosen else "")
                    elif allow_empty:
                        chosen_label = tr("act.label_select_none")
                    else:
                        chosen_label = ", ".join(
                            prompt.options[i].label if 0 <= i < len(prompt.options) else f"#{i}" for i in chosen
                        )
                    act_ok, act_err = self._exec_select_list(
                        hwnd, prompt, chosen, False, steps, search_text=search_q, retry=sequence_check is None
                    )
            elif prompt.kind == "SELECT_TARGET" and indices is not None and not cancel:
                chosen = list(indices)
                chosen_label = ", ".join(
                    prompt.options[i].label if 0 <= i < len(prompt.options) else f"#{i}" for i in chosen
                )
                act_ok, act_err = self._exec_select_target(hwnd, prompt, chosen, steps)
            elif prompt.kind == "DIALOG" and indices is not None and not cancel:
                chosen = list(indices)
                if not chosen:
                    return ActionResult(
                        ok=False,
                        message=tr("act.dialog_needs_indices"),
                        prompt_kind=prompt.kind,
                        snapshot=snap,
                    )
                for ci in chosen:
                    if not (0 <= ci < len(prompt.options)):
                        return ActionResult(
                            ok=False,
                            message=tr("act.option_out_of_range", ci=ci, options_count=len(prompt.options) - 1),
                            prompt_kind=prompt.kind,
                            snapshot=snap,
                        )
                chosen_opts = [prompt.options[ci] for ci in chosen]
                chosen_label = ", ".join(o.label for o in chosen_opts)
                act_ok, act_err = self._exec_dialog(
                    hwnd, chosen_opts[0], steps, opts=chosen_opts, prompt=prompt
                )
            else:
                if cancel or index == -1:
                    pass_opt = next((o for o in prompt.options if o.action_type in ("pass", "cancel")), None)
                    if pass_opt is None and prompt.kind == "DIALOG" and len(prompt.options) >= 2:
                        pass_opt = prompt.options[1]
                    if pass_opt is None:
                        self._right_click_cancel(hwnd, steps, "generic_cancel")
                        act_ok, act_err = True, ""
                        chosen_label = tr("act.label_cancel")
                    else:
                        index = pass_opt.index
                        opt = pass_opt
                        chosen_label = opt.label
                        if prompt.kind in ("CHECK_TIMING", "CHECK_CHAIN", "SUMMON_CHANCE"):
                            act_ok, act_err = self._exec_timing_or_chain(hwnd, prompt, opt, steps)
                        elif prompt.kind == "DIALOG":
                            act_ok, act_err = self._exec_dialog(hwnd, opt, steps, prompt=prompt)
                        elif prompt.kind == "SELECT_TARGET":
                            act_ok, act_err = self._exec_select_target(hwnd, prompt, [opt.index], steps, retry=sequence_check is None)
                        else:
                            self._right_click_cancel(hwnd, steps, "generic_cancel")
                            act_ok, act_err = True, ""
                else:
                    if index is None:
                        return ActionResult(
                            ok=False,
                            message=tr("act.needs_index", options_count=len(prompt.options) - 1),
                            prompt_kind=prompt.kind,
                            snapshot=snap,
                        )
                    if not (0 <= index < len(prompt.options)):
                        return ActionResult(
                            ok=False,
                            message=tr("act.option_out_of_range", ci=index, options_count=len(prompt.options) - 1),
                            prompt_kind=prompt.kind,
                            snapshot=snap,
                        )
                    opt = prompt.options[index]
                    chosen_label = opt.label
                    if prompt.kind == "DUEL_END":
                        act_ok, act_err = self._exec_duel_end(hwnd, opt, steps)
                    elif prompt.kind == "DRAW_PHASE" or opt.action_type == "draw":
                        act_ok, act_err = self._exec_draw(hwnd, steps)
                    elif prompt.kind in ("IDLE", "BATTLE"):
                        if opt.action_type == "phase":
                            act_ok, act_err = self._exec_phase_change(
                                hwnd, int(opt.meta["target_phase"]), steps
                            )
                        else:
                            act_ok, act_err = self._exec_card_command(hwnd, opt, steps, retry=sequence_check is None)
                    elif prompt.kind == "SELECT_PLACE":
                        act_ok, act_err = self._exec_select_place(hwnd, opt, steps)
                    elif prompt.kind == "SELECT_STAND":
                        act_ok, act_err = self._exec_select_stand(hwnd, opt, steps)
                    elif prompt.kind == "SELECT_TARGET":
                        act_ok, act_err = self._exec_select_target(hwnd, prompt, [opt.index], steps, retry=sequence_check is None)
                    elif prompt.kind == "DIALOG":
                        act_ok, act_err = self._exec_dialog(hwnd, opt, steps, prompt=prompt)
                    elif prompt.kind in ("CHECK_TIMING", "CHECK_CHAIN", "SUMMON_CHANCE"):
                        act_ok, act_err = self._exec_timing_or_chain(hwnd, prompt, opt, steps)
                    else:
                        act_ok, act_err = False, tr("act.unsupported_kind", kind=prompt.kind)
        except Exception as exc:
            return ActionResult(
                ok=False,
                message=tr("act.exception", exc=exc),
                prompt_kind=prompt.kind,
                chosen_label=chosen_label,
                steps=steps,
                snapshot=snap,
            )

        if not act_ok:
            return ActionResult(
                ok=False,
                message=act_err or tr("act.failed"),
                prompt_kind=prompt.kind,
                chosen_label=chosen_label,
                steps=steps,
                snapshot=snap,
            )

        # Wait for state to advance to the next actionable prompt (or duel end)
        if wait_next:
            deadline = time.monotonic() + max(0.5, min(timeout_sec, 60.0))
            last_snap = snap
            was_duel_end = prompt.kind == "DUEL_END"
            stale_until = time.monotonic() + 2.5
            untouched, reclicks = True, 0  # untouched: every read since the click showed the very same prompt
            while time.monotonic() < deadline:
                time.sleep(0.05)
                cur = self.reader.read_snapshot()
                last_snap = cur
                if was_duel_end:
                    if not cur.in_duel:
                        return ActionResult(
                            ok=True,
                            message=tr("act.left_result"),
                            prompt_kind=prompt.kind,
                            chosen_label=chosen_label,
                            steps=steps,
                            snapshot=cur,
                        )
                    if not cur.duel_over and cur.needs_action and cur.prompt is not None:
                        return ActionResult(
                            ok=True,
                            message=tr("act.retried"),
                            prompt_kind=prompt.kind,
                            chosen_label=chosen_label,
                            steps=steps,
                            snapshot=cur,
                        )
                    continue
                if not cur.in_duel:
                    return ActionResult(
                        ok=True,
                        message=tr("act.done_left_duel"),
                        prompt_kind=prompt.kind,
                        chosen_label=chosen_label,
                        steps=steps,
                        snapshot=cur,
                    )
                if cur.duel_over:
                    if cur.prompt is not None and cur.prompt.kind == "DUEL_END":
                        return ActionResult(
                            ok=True,
                            message=tr("act.done_duel_over"),
                            prompt_kind=prompt.kind,
                            chosen_label=chosen_label,
                            steps=steps,
                            snapshot=cur,
                        )
                    # Wait briefly for DuelEndOperation step==8 to become clickable
                    continue
                if (
                    not cur.needs_action
                    or cur.prompt is None
                    or cur.prompt.signature != before_sig
                    or cur.log_size != snap.log_size
                ):
                    untouched = False
                elif sequence_check is None and untouched and reclicks < 2 and self._reclick_if_lost(hwnd, steps):
                    reclicks += 1
                    continue
                if cur.needs_action and cur.prompt is not None and cur.prompt.signature != before_sig:
                    # Never trust a single read: the old board lingers after an answer, and input opens
                    # ~50 ms before a list is shown (which then reads as a field target selection)
                    on_board = cur.prompt.kind in ("IDLE", "BATTLE")
                    if on_board and time.monotonic() < stale_until and self._command_submitted():
                        continue
                    time.sleep(0.2 if on_board else 0.12)
                    again = self.reader.read_snapshot()
                    if again.prompt is None or again.prompt.signature != cur.prompt.signature:
                        continue
                    cur = again
                    return ActionResult(
                        ok=True,
                        message=tr("act.done_next"),
                        advanced=True,
                        prompt_kind=prompt.kind,
                        chosen_label=chosen_label,
                        steps=steps,
                        snapshot=cur,
                    )
            return ActionResult(
                ok=True,
                message=(
                    tr("act.no_change")
                    if untouched and not was_duel_end
                    else tr("act.sent_timeout")
                ),
                prompt_kind=prompt.kind,
                chosen_label=chosen_label,
                steps=steps,
                snapshot=last_snap,
            )

        return ActionResult(
            ok=True,
            message=tr("act.done"),
            prompt_kind=prompt.kind,
            chosen_label=chosen_label,
            steps=steps,
            snapshot=self.reader.read_snapshot(),
        )

    def _exec_duel_end(self, hwnd: int, opt: PromptOption, steps: List[str]) -> Tuple[bool, str]:
        """Click nextButton ('确认') or retryButton ('重试') on DuelEndOperation."""
        want_retry = opt.action_type == "duel_end_retry" or opt.meta.get("duel_end") == "retry"
        deadline = time.monotonic() + 3.0
        target_btn: Optional[OwnedRef] = None
        while time.monotonic() < deadline:
            ctx = self._ctx()
            ctx.begin_snapshot()
            dc = ctx.get_class("YgomGame.Duel.DuelClient").try_get("instance")
            deo = dc.try_get("duelEndOperation") if isinstance(dc, OwnedRef) else None
            if isinstance(deo, OwnedRef) and deo.try_get("step") == 8:
                mobj = deo.try_get("msgObj")
                if isinstance(mobj, OwnedRef):
                    cand = mobj.try_get("retryButton" if want_retry else "nextButton")
                    if isinstance(cand, OwnedRef) and _vp_center(cand) is not None:
                        target_btn = cand
                        break
            time.sleep(0.1)
        if target_btn is None:
            return False, tr("act.no_end_button")
        return self._click_button(
            hwnd,
            target_btn,
            "DuelEndRetry" if want_retry else "DuelEndNext",
            steps,
            post_wait=0.8,
        )

    def read_ui(self, include_duel_field: bool = False) -> UISnapshot:
        """Read zero-OCR UI snapshot using exact current Master Duel client viewport."""
        ok, err = self.reader.ensure_connected()
        if not ok or self.reader._pid is None:
            return UISnapshot(connected=False, error=err)
        viewport = (3200.0, 1800.0)
        if IS_WINDOWS:
            hwnd = self.win.find_window(self.reader._pid)
            if hwnd:
                _, _, cw, ch = self.win.get_client_geometry(hwnd)
                if cw > 0 and ch > 0:
                    viewport = (float(cw), float(ch))
        return self.reader.read_ui_snapshot(
            pid=self.reader._pid, viewport=viewport, include_duel_field=include_duel_field
        )

    def click_ui(
        self,
        index: Optional[int] = None,
        match: Optional[str] = None,
        wait_change: bool = True,
        timeout_sec: float = 10.0,
        turn_order: Optional[str] = None,
    ) -> UIActionResult:
        """Click an active UI button (out-of-duel menus, ResultView, dialogs, coin-toss, etc.)."""
        if not IS_WINDOWS:
            return UIActionResult(ok=False, message=tr("act.win32_only"))
        ok, err = self.reader.ensure_connected()
        if not ok or self.reader._pid is None:
            return UIActionResult(ok=False, message=err or tr("act.not_connected"))
        hwnd = self.win.find_window(self.reader._pid)
        if not hwnd:
            return UIActionResult(ok=False, message=tr("act.no_window", pid=self.reader._pid))

        ui_snap = self.read_ui(include_duel_field=False)
        if not ui_snap.connected:
            return UIActionResult(ok=False, message=ui_snap.error or tr("act.ui_read_failed"), ui_snapshot=ui_snap)
        if not ui_snap.buttons:
            return UIActionResult(
                ok=False,
                message=tr("act.ui_no_buttons", top_view=ui_snap.top_view),
                ui_snapshot=ui_snap,
            )

        target: Optional[UIButtonInfo] = None
        if index is not None:
            if not (0 <= index < len(ui_snap.buttons)):
                return UIActionResult(
                    ok=False,
                    message=tr("act.ui_out_of_range", index=index, buttons_count=len(ui_snap.buttons) - 1),
                    ui_snapshot=ui_snap,
                )
            target = ui_snap.buttons[index]
        elif match:
            q = match.strip().lower()
            # Exact label or text match first, then substring match on label / texts / go_path / group
            for b in ui_snap.buttons:
                if q in (b.label.lower(), b.match_label.lower()) or any(t.lower() == q for t in b.texts):
                    target = b
                    break
            if target is None:
                for b in ui_snap.buttons:
                    hay = f"{b.label} {b.match_label} {' '.join(b.texts)} {b.go_path} {b.group}".lower()
                    if q in hay:
                        target = b
                        break
            if target is None:
                avail = ", ".join(f"{b.index}:{b.label}" for b in ui_snap.buttons[:12])
                return UIActionResult(
                    ok=False,
                    message=tr("act.ui_no_match", top_view=ui_snap.top_view, match=match, avail=avail),
                    ui_snapshot=ui_snap,
                )
        else:
            return UIActionResult(
                ok=False,
                message=tr("act.ui_needs_target"),
                ui_snapshot=ui_snap,
            )

        if turn_order is not None and not (
            turn_order in ("first", "second") and wait_change
            and ui_snap.top_view == "ColosseumInfoViewController"
            and any(t.strip().lower() in ("标准", "standard") for t in ui_snap.dialog_texts)
            and target.group == "ColosseumInfo" and target.match_label.strip() == "DUEL"
        ):
            return UIActionResult(ok=False, message=tr("act.turn_order_unsupported"), ui_snapshot=ui_snap)
        if target.btn_ref is None:
            return UIActionResult(ok=False, message=tr("act.ui_bad_reference", label=target.label), ui_snapshot=ui_snap)

        before_sig = ui_snap.signature
        steps: List[str] = []
        click_ok, click_err = self._click_button(
            hwnd, target.btn_ref, f"UI({target.label})", steps, strict_hover=True, post_wait=0.4
        )
        if not click_ok:
            return UIActionResult(
                ok=False,
                message=click_err or tr("act.ui_click_failed"),
                chosen_label=target.label,
                steps=steps,
                ui_snapshot=self.read_ui(),
            )

        if turn_order is not None:
            return self._choose_turn_once(hwnd, turn_order, steps)
        if wait_change:
            deadline = time.monotonic() + max(0.5, min(timeout_sec, 45.0))
            latest = ui_snap
            changed_once = False
            while time.monotonic() < deadline:
                time.sleep(0.25)
                latest = self.read_ui()
                if latest.signature != before_sig:
                    changed_once = True
                    # If we entered an active duel or landed on a non-empty UI screen, settle briefly and return
                    if latest.in_duel and not latest.duel_over and latest.top_view == "DuelClient":
                        return UIActionResult(
                            ok=True,
                            message=tr("act.ui_entered_duel"),
                            chosen_label=target.label,
                            steps=steps,
                            ui_snapshot=latest,
                        )
                    if latest.buttons:
                        time.sleep(0.25)
                        latest = self.read_ui()
                        return UIActionResult(
                            ok=True,
                            message=tr("act.ui_entered", label=target.label, top_view=latest.top_view),
                            chosen_label=target.label,
                            steps=steps,
                            ui_snapshot=latest,
                        )
            msg = (
                tr("act.ui_loading", label=target.label)
                if changed_once
                else tr("act.ui_no_change", label=target.label)
            )
            return UIActionResult(
                ok=True,
                message=msg,
                chosen_label=target.label,
                steps=steps,
                ui_snapshot=latest,
            )

        return UIActionResult(
            ok=True,
            message=tr("act.ui_clicked", label=target.label),
            chosen_label=target.label,
            steps=steps,
            ui_snapshot=self.read_ui(),
        )

    def _choose_turn_once(self, hwnd: int, order: str, steps: List[str]) -> UIActionResult:
        """Consume a preference inside this click only. Never submit another match."""
        deadline = time.monotonic() + 45.0
        entered = False
        latest = None
        reason = tr("act.turn_timeout")
        while time.monotonic() < deadline:
            latest = self.read_ui()
            if not latest.connected or latest.in_duel or latest.dialog_stack:
                reason = tr("act.turn_interrupted")
                break
            # A frame without an active page is normal between matching and the toss.
            if latest.top_view in ("", "Unknown") and not latest.buttons:
                time.sleep(0.08)
                continue
            if any("对手正在选择" in t for t in latest.dialog_texts):
                reason = tr("act.turn_opponent")
                break
            if latest.top_view == "ColosseumInfoViewController" and not entered:
                time.sleep(0.08)
                continue
            if latest.top_view not in ("PvpMenuMatchingViewController", "DuelStartViewController"):
                reason = tr("act.turn_left_queue")
                break
            entered = True
            choices = {}
            for b in latest.buttons:
                node = b.go_path.rsplit("/", 1)[-1]
                for key, path, labels in (
                    ("first", "ButtonFirst", ("先攻", "Going First")),
                    ("second", "ButtonSecond", ("后攻", "Going Second")),
                ):
                    if node == path or b.match_label.strip() in labels or any(t in labels for t in b.texts):
                        choices.setdefault(key, []).append(b)
            if all(len(choices.get(k, [])) == 1 for k in ("first", "second")):
                b = choices[order][0]
                if b.btn_ref is None or choices["first"][0] is choices["second"][0]:
                    reason = tr("act.turn_ambiguous")
                    break
                ok, err = self._click_button(hwnd, b.btn_ref, f"UI({b.label})", steps,
                                             strict_hover=True, post_wait=0.12)
                reason = tr("act.turn_chosen", label=b.label) if ok else tr("act.turn_unconfirmed", error=err)
                latest = self.read_ui()
                break
            time.sleep(0.08)
        # The queue click succeeded even if the opponent got to choose.
        return UIActionResult(ok=True, message=tr("act.turn_result", reason=reason),
                              chosen_label="DUEL", steps=steps, ui_snapshot=latest)

    def surrender(self, wait_end: bool = True, timeout_sec: float = 15.0) -> ActionResult:
        """Safely surrender the current duel: DuelHUD menu -> SurrenderButton -> CommonDialog Confirm."""
        if not IS_WINDOWS:
            return ActionResult(ok=False, message=tr("act.win32_only"))
        ok, err = self.reader.ensure_connected()
        if not ok or self.reader._pid is None:
            return ActionResult(ok=False, message=err or tr("act.not_connected"))
        hwnd = self.win.find_window(self.reader._pid)
        if not hwnd:
            return ActionResult(ok=False, message=tr("act.no_window", pid=self.reader._pid))

        snap = self.reader.read_snapshot()
        if not snap.in_duel:
            return ActionResult(ok=False, message=tr("surrender.not_in_duel"), snapshot=snap)
        if snap.duel_over:
            return ActionResult(ok=False, message=tr("surrender.already_over"), snapshot=snap)

        steps: List[str] = []
        _, _, cw, ch = self.win.get_client_geometry(hwnd)
        ui = self.read_ui()

        # Step 1: Open SettingMenuViewController if not already open
        if ui.top_view not in ("SettingMenuViewController", "CommonDialogViewController"):
            menu_btn: Optional[OwnedRef] = None
            for b in ui.buttons:
                if b.group == "DuelHUD" and b.x < cw * 0.12 and b.y > ch * 0.80:
                    menu_btn = b.btn_ref
                    break
            if menu_btn is None:
                return ActionResult(
                    ok=False,
                    message=tr("surrender.no_menu_button"),
                    steps=steps,
                    snapshot=snap,
                )
            ok1, err1 = self._click_button(hwnd, menu_btn, "DuelMenu", steps, post_wait=0.5)
            if not ok1:
                return ActionResult(ok=False, message=tr("surrender.menu_failed", error=err1), steps=steps, snapshot=snap)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                ui = self.read_ui()
                if ui.top_view == "SettingMenuViewController" and ui.buttons:
                    break
                time.sleep(0.15)

        # Step 2: Click SurrenderButton inside SettingMenuViewController
        if ui.top_view == "SettingMenuViewController":
            sur_btn = next(
                (
                    b
                    for b in ui.buttons
                    if "SurrenderButton" in b.go_path or "投降" in b.match_label or "surrender" in b.match_label.lower()
                ),
                None,
            )
            if sur_btn is None or sur_btn.btn_ref is None:
                return ActionResult(
                    ok=False,
                    message=tr("surrender.no_button"),
                    steps=steps,
                    snapshot=snap,
                )
            ok2, err2 = self._click_button(hwnd, sur_btn.btn_ref, "SurrenderButton", steps, post_wait=0.5)
            if not ok2:
                return ActionResult(ok=False, message=tr("surrender.click_failed", error=err2), steps=steps, snapshot=snap)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                ui = self.read_ui()
                if ui.dialog_stack and ui.buttons:
                    break
                time.sleep(0.15)

        # Step 3: Confirm surrender in CommonDialogViewController
        if ui.dialog_stack:
            yes_btn = next(
                (
                    b
                    for b in ui.buttons
                    if button_has(b, ("是", "确定", "确认", "yes", "ok", "surrender"))
                ),
                None,
            )
            if yes_btn is None and len(ui.buttons) >= 2:
                # Positive button is on the right side
                yes_btn = max(ui.buttons, key=lambda b: b.x)
            if yes_btn is None or yes_btn.btn_ref is None:
                return ActionResult(
                    ok=False,
                    message=tr("surrender.no_yes_button"),
                    steps=steps,
                    snapshot=snap,
                )
            ok3, err3 = self._click_button(hwnd, yes_btn.btn_ref, f"Confirm({yes_btn.label})", steps, post_wait=0.6)
            if not ok3:
                return ActionResult(ok=False, message=tr("surrender.confirm_failed", error=err3), steps=steps, snapshot=snap)
        else:
            return ActionResult(
                ok=False,
                message=tr("surrender.no_dialog"),
                steps=steps,
                snapshot=snap,
            )

        if wait_end:
            deadline = time.monotonic() + max(1.0, min(timeout_sec, 45.0))
            last_snap = snap
            while time.monotonic() < deadline:
                time.sleep(0.2)
                cur = self.reader.read_snapshot()
                last_snap = cur
                if not cur.in_duel:
                    return ActionResult(
                        ok=True,
                        message=tr("surrender.done_left"),
                        prompt_kind="SURRENDER",
                        chosen_label=tr("surrender.label"),
                        steps=steps,
                        snapshot=cur,
                    )
                if cur.duel_over and cur.prompt is not None and cur.prompt.kind == "DUEL_END":
                    return ActionResult(
                        ok=True,
                        message=tr("surrender.done"),
                        prompt_kind="DUEL_END",
                        chosen_label=tr("surrender.label"),
                        steps=steps,
                        snapshot=cur,
                    )
            return ActionResult(
                ok=True,
                message=tr("surrender.sent_timeout"),
                prompt_kind="SURRENDER",
                chosen_label=tr("surrender.label"),
                steps=steps,
                snapshot=last_snap,
            )

        return ActionResult(
            ok=True,
            message=tr("surrender.sent"),
            prompt_kind="SURRENDER",
            chosen_label=tr("surrender.label"),
            steps=steps,
            snapshot=self.reader.read_snapshot(),
        )

    def _resolve_hwnd(self) -> Tuple[Optional[int], str]:
        if not IS_WINDOWS:
            return None, tr("act.win32_side")
        pid = self.reader._pid
        if pid is not None:
            hwnd = self.win.find_window(pid)
            if hwnd:
                return hwnd, ""
        ok, err = self.reader.ensure_connected()
        if ok and self.reader._pid is not None:
            hwnd = self.win.find_window(self.reader._pid)
            if hwnd:
                return hwnd, ""
        # Fallback: locate process window even if IL2CPP isn't ready yet (e.g. boot screen)
        from .il2cpp import find_masterduel_pid

        pid = find_masterduel_pid()
        if pid is None:
            return None, err or tr("act.no_process")
        hwnd = self.win.find_window(pid)
        if not hwnd:
            return None, tr("act.no_window", pid=pid)
        return hwnd, ""

    def screenshot(
        self,
        fmt: str = "jpeg",
        quality: int = 82,
        max_width: int = 1280,
        grid: bool = False,
        save_path: Optional[str] = None,
        ensure_fg: bool = False,
    ) -> Any:
        from .screen import ScreenshotResult, capture_window_screenshot

        hwnd, err = self._resolve_hwnd()
        if not hwnd:
            return ScreenshotResult(ok=False, error=err)
        return capture_window_screenshot(
            hwnd=hwnd,
            fmt=fmt,
            quality=quality,
            max_width=max_width,
            grid=grid,
            save_path=save_path,
            ensure_fg=ensure_fg,
        )

    def custom_input(
        self,
        action: str,
        x: Optional[float] = None,
        y: Optional[float] = None,
        x2: Optional[float] = None,
        y2: Optional[float] = None,
        coord_mode: str = "auto",
        ref_width: Optional[int] = None,
        ref_height: Optional[int] = None,
        delta: int = 0,
        steps: int = 1,
        key: Optional[str] = None,
        text: Optional[str] = None,
        hold_ms: int = 50,
        post_wait_ms: int = 350,
    ) -> Any:
        from .screen import CustomInputResult, send_custom_input

        hwnd, err = self._resolve_hwnd()
        if not hwnd:
            return CustomInputResult(ok=False, action=action, message=err)
        return send_custom_input(
            hwnd=hwnd,
            action=action,
            x=x,
            y=y,
            x2=x2,
            y2=y2,
            coord_mode=coord_mode,
            ref_width=ref_width,
            ref_height=ref_height,
            delta=delta,
            steps=steps,
            key=key,
            text=text,
            hold_ms=hold_ms,
            post_wait_ms=post_wait_ms,
            ensure_fg=True,
        )
