"""Master Duel live board state, legal actions, and timing reader."""

from __future__ import annotations

import hashlib
import math
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .carddb import CardDB
from .constants import (
    ACTIVATE_CONFIRM_MODES,
    CMD_BIT_LABELS,
    CMD_BITS,
    DLG_TYPE_LABELS,
    DLG_TYPES,
    LIST_TYPES,
    MD_PHASE_LABELS,
    MD_PHASES,
    MENU_ACT_LABELS,
    MENU_ACT_TYPES,
    POS_DECK,
    POS_EMZ_LEFT,
    POS_EMZ_RIGHT,
    POS_EXCLUDE,
    POS_EXTRA,
    POS_FIELD,
    POS_GRAVE,
    POS_HAND,
    POS_MZONE_END,
    POS_MZONE_START,
    POS_SZONE_END,
    POS_SZONE_START,
    TYPE_XYZ,
    decode_cmd_bits,
    decode_movable_phases,
    decode_pos_mask,
    pos_short_label,
)
from .i18n import tr
from .il2cpp import (
    DEFAULT_HELPER_EXE,
    MemoryTransport,
    Metadata,
    OwnedContext,
    OwnedRef,
    find_masterduel_pid,
)
from .state import CardSnapshot, DuelSnapshot, PendingPrompt, PlayerBoard, PromptOption
from .ui_tree import UISnapshot, go_from_component, go_is_active, read_ui_snapshot_from_ctx

def _remaining_seconds(turn: Any, duel: Any) -> int:
    """The client spends the turn allowance before the shared reserve."""
    return int(sum(x for x in (turn, duel)
                   if type(x) in (int, float) and math.isfinite(x) and x > 0))


# Command bits that represent real player decisions (ignore passive Look/Surrender)
ACTIONABLE_CMD_BITS = {
    "Attack",
    "SummonSp",
    "Action",
    "Summon",
    "Reverse",
    "SetMonst",
    "Set",
    "Pendulum",
    "TurnAtk",
    "TurnDef",
    "Draw",
}


class MasterDuelReader:
    """Persistent read-only Master Duel memory reader with fast timing polling."""

    def __init__(
        self,
        carddb: Optional[CardDB] = None,
        helper_exe: Optional[str | Path] = None,
    ) -> None:
        self.db = carddb or CardDB()
        self.helper_exe = Path(helper_exe) if helper_exe else DEFAULT_HELPER_EXE
        self._mem: Optional[MemoryTransport] = None
        self._ctx: Optional[OwnedContext] = None
        self._pid: Optional[int] = None
        self._pid_checked = 0.0
        self._meta_cache: Dict[str, Metadata] = {}

    def close(self) -> None:
        if self._mem is not None:
            self._mem.close()
        self._mem = None
        self._ctx = None
        self._pid = None

    def ensure_connected(self, pid: Optional[int] = None) -> Tuple[bool, str]:
        now = time.monotonic()
        if pid is None and self._mem is not None and self._ctx is not None and now - self._pid_checked < 3.0 and self._mem.is_alive():
            return True, ""
        target_pid = pid or find_masterduel_pid()
        self._pid_checked = now
        if not target_pid:
            self.close()
            return False, tr("prompt.no_process")

        if (
            self._mem is not None
            and self._ctx is not None
            and self._pid == target_pid
            and self._mem.is_alive()
        ):
            return True, ""

        self.close()
        try:
            mem, ctx = OwnedContext.connect(
                target_pid, exe_path=self.helper_exe, metadata_cache=self._meta_cache
            )
            self._mem = mem
            self._ctx = ctx
            self._pid = target_pid
            return True, ""
        except Exception as exc:
            self.close()
            return False, tr("prompt.connect_failed", target_pid=target_pid, exc=exc)

    def _get_engine_work(self, eng: Optional[OwnedRef]) -> Tuple[Optional[OwnedRef], str]:
        if not isinstance(eng, OwnedRef):
            return None, ""
        is_online = bool(eng.try_get("isOnlineMode", False))
        pvp = eng.try_get("pvpWork")
        thread = eng.try_get("threadWork")
        if is_online and isinstance(pvp, OwnedRef):
            return pvp, "pvpWork"
        if isinstance(thread, OwnedRef) and isinstance(thread.try_get("currentEngineData"), OwnedRef):
            return thread, "threadWork"
        if isinstance(pvp, OwnedRef):
            return pvp, "pvpWork"
        if isinstance(thread, OwnedRef):
            return thread, "threadWork"
        return None, ""

    @staticmethod
    def _btn_visible_on_screen(btn: Any) -> bool:
        """True if a SelectionButton's viewPoints quad has positive y (not slid off-screen below)."""
        if not isinstance(btn, OwnedRef):
            return False
        vp = btn.try_get("viewPoints")
        if not isinstance(vp, OwnedRef):
            return False
        arr = vp.as_array(4)
        if not arr:
            return False
        ys: List[float] = []
        xs: List[float] = []
        for v in arr:
            if isinstance(v, OwnedRef):
                x = v.try_get("x")
                y = v.try_get("y")
                if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                    xs.append(float(x))
                    ys.append(float(y))
        if not ys or (all(x == 0.0 for x in xs) and all(y == 0.0 for y in ys)):
            return False
        return (sum(ys) / len(ys)) > 5.0

    @staticmethod
    def _component_is_active(comp: Any, default_if_no_go: bool = True) -> bool:
        """True if a Unity Component's native GameObject is active."""
        if not isinstance(comp, OwnedRef):
            return False
        go = go_from_component(comp.c, comp)
        if go:
            return go_is_active(comp.c, go)
        return default_if_no_go

    @staticmethod
    def _read_tmp_text(obj: Any) -> str:
        """Safely read clean text from a string or TMP_Text/Text OwnedRef."""
        if isinstance(obj, str):
            raw = obj
        elif isinstance(obj, OwnedRef):
            raw = obj.try_any("m_text", "m_Text", "text", default="")
            if not isinstance(raw, str):
                return ""
        else:
            return ""
        return " ".join(re.sub(r"<[^>]+>", "", raw).split()).strip()

    def _is_csl_visible(self, csl: Any) -> bool:
        """True when CardSelectionList is actually open on-screen (standard OR compact bottom-bar mode)."""
        if not isinstance(csl, OwnedRef):
            return False
        if bool(csl.try_get("m_Closing", False)):
            return False
        is_open = bool(csl.try_get("m_Open", False))
        is_wait = bool(csl.try_get("m_IsWaitInput", False))
        if is_open and is_wait:
            return True
        if is_open:
            return True
        # Compact bottom-bar mode (e.g. discard from hand, m_ListType==10) has m_Open=False,
        # m_IsWaitInput=True, and on-screen m_DecideButton / m_DecisionButton / arrows (y > 5).
        # Sort / multi-select lists (e.g. Card Advance, m_ListType==8) can also clear m_Open/m_IsWaitInput
        # while m_DecideButton remains active, interactable, and visible on-screen awaiting confirmation.
        if is_wait:
            for bname in ("m_DecideButton", "m_DecisionButton", "m_CloseButton", "m_ArrowLeft", "m_ArrowRight"):
                if self._btn_visible_on_screen(csl.try_get(bname)):
                    return True
        if bool(csl.try_get("m_UseDecideButton", False)):
            for bname in ("m_DecideButton", "m_DecisionButton"):
                dbtn = csl.try_get(bname)
                if (
                    isinstance(dbtn, OwnedRef)
                    and bool(dbtn.try_get("_interactable", False))
                    and self._component_is_active(dbtn)
                    and self._btn_visible_on_screen(dbtn)
                ):
                    return True
        # CardDeclare (e.g. The True Name / Mind Crush, m_ListType==20..30) opens with
        # m_Open=False, m_IsWaitInput=False, itemMax=0, m_DecideButton._interactable=False,
        # while m_InputFiled.m_InputButtonCache sits at ~40% viewport height AND m_DecideButton is on-screen (y > 5).
        # Once CardDeclare closes, the window tweens downward: m_InputButtonCache drops to y~91 and m_DecideButton to y~-285!
        inp_ref = csl.try_any("m_InputFiled", "m_InputField", default=None)
        if isinstance(inp_ref, OwnedRef) and self._component_is_active(inp_ref):
            inp_btn = inp_ref.try_get("m_InputButtonCache")
            dec_btn = csl.try_get("m_DecideButton")
            if (
                isinstance(inp_btn, OwnedRef)
                and self._component_is_active(inp_btn)
                and self._btn_visible_on_screen(inp_btn)
                and self._btn_visible_on_screen(dec_btn)
            ):
                return True
        return False

    def read_ui_snapshot(
        self,
        pid: Optional[int] = None,
        viewport: Tuple[float, float] = (3200.0, 1800.0),
        include_duel_field: bool = False,
    ) -> UISnapshot:
        """Read zero-OCR Unity UI snapshot (view stacks, dialog text, clickable buttons)."""
        ok, err = self.ensure_connected(pid)
        if not ok or self._ctx is None:
            return UISnapshot(connected=False, error=err)
        ctx = self._ctx
        ctx.begin_snapshot()
        try:
            return read_ui_snapshot_from_ctx(
                ctx, pid=self._pid, viewport=viewport, include_duel_field=include_duel_field
            )
        except Exception as exc:
            if "MemoryHost" in str(exc) or "Invalid read" in str(exc):
                self.close()
            return UISnapshot(connected=False, pid=self._pid, error=tr("prompt.ui_read_failed", exc=exc))

    def read_fast_timing(self, pid: Optional[int] = None) -> Dict[str, Any]:
        """Ultra-fast poll (~5-15ms) checking only timing/prompt/turn signals."""
        ok, err = self.ensure_connected(pid)
        if not ok or self._ctx is None:
            return {"connected": False, "in_duel": False, "needs_action": False, "error": err}

        ctx = self._ctx
        ctx.begin_snapshot()
        try:
            dc = ctx.get_class("YgomGame.Duel.DuelClient").try_get("instance")
            if not isinstance(dc, OwnedRef):
                return {
                    "connected": True,
                    "pid": self._pid,
                    "in_duel": False,
                    "needs_action": False,
                    "signature": "out_of_duel",
                }
            w = dc.try_get("effectWorker")
            hud = dc.try_get("duelHUD")
            if not isinstance(w, OwnedRef):
                return {
                    "connected": True,
                    "pid": self._pid,
                    "in_duel": False,
                    "needs_action": False,
                    "signature": "no_worker",
                }
            duel_over = bool(w.try_get("duelOver", False))
            inputting = bool(w.try_get("inputting", False))
            input_avail = bool(w.try_get("inputAvailable", False))
            act = w.try_get("currentActType", 0)
            if not isinstance(act, int):
                act = 0
            cur_view = w.try_get("currentViewType", 0)
            if not isinstance(cur_view, int):
                cur_view = 0
            turn = w.try_get("localTurn", 0)
            phase = w.try_get("localPhase", 6)
            cmd_op = w.try_get("commandOperation")
            cmd_active = bool(cmd_op.try_get("activate", False)) if isinstance(cmd_op, OwnedRef) else False
            cmd_dec_loc = bool(cmd_op.try_get("decideLocation", False)) if isinstance(cmd_op, OwnedRef) else False
            cmd_dec_cmd = bool(cmd_op.try_get("decideCommand", False)) if isinstance(cmd_op, OwnedRef) else False
            cmd_cid = cmd_op.try_get("cardID", 0) if isinstance(cmd_op, OwnedRef) else 0

            stand_op = w.try_get("selectStandOperation")
            stand_active = bool(stand_op.try_get("activate", False)) if isinstance(stand_op, OwnedRef) else False
            stand_dec_loc = bool(stand_op.try_get("decideLocation", False)) if isinstance(stand_op, OwnedRef) else False
            stand_dec_cmd = bool(stand_op.try_get("decideCommand", False)) if isinstance(stand_op, OwnedRef) else False
            stand_cid = stand_op.try_get("cardID", 0) if isinstance(stand_op, OwnedRef) else 0
            stand_uid = stand_op.try_any("uniqueID", "uniqueId", "uid", default=0) if isinstance(stand_op, OwnedRef) else 0
            if not isinstance(stand_uid, int):
                stand_uid = 0
            stand_cc = stand_op.try_get("cardCommandEx") if isinstance(stand_op, OwnedRef) else None
            stand_open = bool(stand_cc.try_get("opening", False)) if isinstance(stand_cc, OwnedRef) else False

            csl = hud.try_get("cardSelectionList") if isinstance(hud, OwnedRef) else None
            csl_open = self._is_csl_visible(csl)
            csl_wait = bool(csl.try_get("m_IsWaitInput", False)) if isinstance(csl, OwnedRef) else False

            log_size = 0
            log = hud.try_get("duellog") if isinstance(hud, OwnedRef) else None
            if isinstance(log, OwnedRef):
                blist = log.try_get("m_LogBaseItemList")
                if isinstance(blist, OwnedRef):
                    sz = blist.try_get("_size", 0)
                    if isinstance(sz, int):
                        log_size = sz

            dlg_type = -1
            dlg_text_id = w.try_get("dlgTextId", 0)
            if not isinstance(dlg_text_id, int):
                dlg_text_id = 0
            list_type = 0
            list_max = 0
            battle_step = 0
            damage_step = 0
            eng = ctx.get_class("YgomGame.Duel.Engine").try_get("s_instance")
            work, _ = self._get_engine_work(eng)
            if isinstance(work, OwnedRef):
                ed = work.try_get("currentEngineData")
                if isinstance(ed, OwnedRef):
                    di = ed.try_get("duelInfo")
                    if isinstance(di, OwnedRef):
                        ns = di.try_get("nCurrentStep", 0)
                        if isinstance(ns, int):
                            battle_step = ns
                        nds = di.try_get("nCurrentDmgStep", 0)
                        if isinstance(nds, int):
                            damage_step = nds
                dlg = work.try_get("currentDialogData")
                if isinstance(dlg, OwnedRef):
                    dt = dlg.try_get("dlgType", -1)
                    if isinstance(dt, int):
                        dlg_type = dt
                lst = work.try_get("currentListData")
                if isinstance(lst, OwnedRef):
                    lt = lst.try_get("listType", 0)
                    if isinstance(lt, int):
                        list_type = lt
                    im = lst.try_get("itemMax", 0)
                    if isinstance(im, int):
                        list_max = im

            any_dlg_showing = False
            for dname in ("confirmDialog", "selectDialog", "okDialog", "pullDownDialog", "diceDialog", "coinDialog"):
                dobj = w.try_get(dname)
                if isinstance(dobj, OwnedRef) and bool(dobj.try_get("isShowing", False)):
                    any_dlg_showing = True
                    break

            draw_op = w.try_get("drawOperation")
            draw_active = (
                isinstance(draw_op, OwnedRef)
                and not bool(draw_op.try_get("finished", True))
                and not bool(draw_op.try_get("isScreenOperated", False))
                and draw_op.try_get("step") == 4
            )

            ritual_dlg = w.try_get("ritualDialog")
            ritual_rem = (
                ritual_dlg.try_get("remainNum", -1)
                if isinstance(ritual_dlg, OwnedRef) and bool(ritual_dlg.try_get("isShowing", False))
                else -1
            )

            active_dlg = any_dlg_showing or (
                (dlg_text_id != 0 or act in (4, 5, 6))
                and 0 <= dlg_type < len(DLG_TYPES)
                and DLG_TYPES[dlg_type] not in ("Close", "Update", "Ritual")
            )
            active_list = (not any_dlg_showing) and (
                csl_open
                or (cur_view == 56 and list_type > 0 and list_max > 0)
            )
            duel_end_ready = False
            if duel_over:
                deo = dc.try_get("duelEndOperation")
                if isinstance(deo, OwnedRef) and deo.try_get("step") == 8 and not bool(deo.try_get("finished", True)):
                    mobj = deo.try_get("msgObj")
                    if isinstance(mobj, OwnedRef) and self._btn_visible_on_screen(mobj.try_get("nextButton")):
                        duel_end_ready = True
            needs_action = (
                duel_end_ready
                or (
                    (not duel_over)
                    and (inputting or draw_active)
                    and (
                        (inputting and input_avail)
                        or act > 0
                        or draw_active
                        or (cmd_active and cmd_dec_cmd and not cmd_dec_loc)
                        or (stand_active and stand_dec_cmd and not stand_dec_loc)
                        or stand_open
                        or active_list
                        or active_dlg
                    )
                )
            )
            sig = (
                f"t{turn}:p{phase}:bs{battle_step}ds{damage_step}:act{act}:v{cur_view}:dr{int(draw_active)}:in{int(inputting)}{int(input_avail)}:"
                f"cmd{int(cmd_active)}{int(cmd_dec_cmd)}{int(cmd_dec_loc)}:{cmd_cid}:"
                f"std{int(stand_active)}{int(stand_dec_cmd)}{int(stand_dec_loc)}{int(stand_open)}:{stand_cid}:{stand_uid}:"
                f"csl{int(csl_open)}{int(csl_wait)}:rit{ritual_rem}:dlg{dlg_type}:{dlg_text_id}:lst{list_type}:{list_max}:log{log_size}:ov{int(duel_over)}:de{int(duel_end_ready)}"
            )
            return {
                "connected": True,
                "pid": self._pid,
                "in_duel": True,
                "duel_over": duel_over,
                "duel_end_ready": duel_end_ready,
                "turn": turn,
                "phase": phase,
                "battle_step": battle_step,
                "damage_step": damage_step,
                "act_type": act,
                "needs_action": needs_action,
                "log_size": log_size,
                "signature": sig,
            }
        except Exception as exc:
            # Reset connection on transport errors so next call reconnects cleanly
            if "MemoryHost" in str(exc) or "Invalid read" in str(exc):
                self.close()
            return {"connected": False, "in_duel": False, "needs_action": False, "error": str(exc)}

    def read_snapshot(self, pid: Optional[int] = None, retries: int = 3) -> DuelSnapshot:
        """Read a full consistent Master Duel snapshot."""
        ok, err = self.ensure_connected(pid)
        if not ok or self._ctx is None:
            return DuelSnapshot(connected=False, error=err)

        last_err = ""
        for attempt in range(max(1, retries)):
            ctx = self._ctx
            if ctx is None:
                ok, err = self.ensure_connected(pid)
                if not ok or self._ctx is None:
                    return DuelSnapshot(connected=False, error=err)
                ctx = self._ctx
            ctx.begin_snapshot()
            try:
                ctx.prefetch_hot()
                snap = self._read_snapshot_once(ctx)
                ctx.remember_hot()
                # Validate memory consistency when inside a duel (retry if game mutated mid-read)
                if snap.in_duel and attempt < retries - 1:
                    if not ctx.validate_snapshot():
                        time.sleep(0.03)
                        continue
                return snap
            except Exception as exc:
                last_err = str(exc)
                if "MemoryHost" in last_err:
                    self.close()
                    ok, err = self.ensure_connected(pid)
                    if not ok:
                        return DuelSnapshot(connected=False, error=err)
                else:
                    time.sleep(0.04)
        return DuelSnapshot(connected=False, pid=self._pid, error=tr("prompt.state_read_failed", last_err=last_err))

    def _read_snapshot_once(self, ctx: OwnedContext) -> DuelSnapshot:
        snap = DuelSnapshot(connected=True, pid=self._pid)

        # 1. Active UI ViewStack
        try:
            mgr = ctx.get_class("YgomGame.Menu.ContentViewControllerManager").try_get("Instance")
            if isinstance(mgr, OwnedRef):
                vs = mgr.try_get("viewStack")
                if isinstance(vs, OwnedRef):
                    snap.view_stack = [v.class_name() for v in vs.as_list(20) if isinstance(v, OwnedRef)]
        except Exception:
            pass

        # 2. Check if currently in a duel
        try:
            dc = ctx.get_class("YgomGame.Duel.DuelClient").try_get("instance")
        except Exception:
            dc = None
        if not isinstance(dc, OwnedRef):
            snap.in_duel = False
            return snap

        w = dc.try_get("effectWorker")
        if not isinstance(w, OwnedRef):
            snap.in_duel = False
            return snap

        g = w.try_get("goManager")
        hud = dc.try_get("duelHUD")
        field_obj = g.try_get("duelField") if isinstance(g, OwnedRef) else None
        if not isinstance(field_obj, OwnedRef):
            snap.in_duel = False
            return snap

        snap.in_duel = True
        near_hand_place = field_obj.try_get("nearHandPlace")
        my_team = near_hand_place.try_get("team", 0) if isinstance(near_hand_place, OwnedRef) else 0
        if not isinstance(my_team, int) or my_team not in (0, 1):
            my_team = 0
        snap.my_team = my_team
        opp_team = 1 - my_team
        snap.duel_key = f"dc:{hex(dc.a)}:t{my_team}"

        # Basic worker status
        snap.duel_start = bool(w.try_get("duelStart", False))
        snap.duel_over = bool(w.try_get("duelOver", False))
        snap.inputting = bool(w.try_get("inputting", False))
        snap.input_available = bool(w.try_get("inputAvailable", False))

        act = w.try_get("currentActType", 0)
        snap.current_act_type = act if isinstance(act, int) else 0
        snap.current_act_type_name = (
            MENU_ACT_TYPES[snap.current_act_type]
            if 0 <= snap.current_act_type < len(MENU_ACT_TYPES)
            else f"Act#{snap.current_act_type}"
        )

        acm = dc.try_get("activateConfirmMode", 0)
        if isinstance(acm, int):
            snap.activate_confirm_mode = ACTIVATE_CONFIRM_MODES.get(acm, str(acm))

        # Timer & HUD LP & Toggle
        if isinstance(hud, OwnedRef):
            near_lp = hud.try_get("nearLPCounter")
            far_lp = hud.try_get("farLPCounter")
            if isinstance(near_lp, OwnedRef):
                v = near_lp.try_get("m_LPCurrent")
                if isinstance(v, int):
                    snap.lp[0] = v
            if isinstance(far_lp, OwnedRef):
                v = far_lp.try_get("m_LPCurrent")
                if isinstance(v, int):
                    snap.lp[1] = v
            toggle = hud.try_get("activateToggle")
            if isinstance(toggle, OwnedRef):
                bm = toggle.try_get("buttonMode")
                if isinstance(bm, int):
                    snap.activate_toggle_mode = ACTIVATE_CONFIRM_MODES.get(bm, str(bm))

        if isinstance(g, OwnedRef):
            timer = g.try_get("duelTimer")
            if isinstance(timer, OwnedRef):
                snap.timer_active = bool(timer.try_get("Active", False))
                snap.timer_is_input = bool(timer.try_get("m_IsPlayerInput", False))
                rt = timer.try_get_volatile("m_RemainInTurn")
                rd = timer.try_get_volatile("m_RemainInDuel")
                snap.time_left = _remaining_seconds(rt, rd)
        lt = w.try_get("localLeftTime")
        tt = w.try_get("localTotalTime")
        if isinstance(lt, int) and lt > 0 and snap.time_left == 0:
            snap.time_left = lt
        if isinstance(tt, int) and tt > 0:
            snap.time_total = tt

        # Fallback turn/phase from RunEffectWorker
        lturn = w.try_get("localTurn", 0)
        lphase = w.try_get("localPhase", 6)
        snap.turn = lturn if isinstance(lturn, int) else 0
        snap.phase = lphase if isinstance(lphase, int) else 6
        snap.phase_name = MD_PHASES[snap.phase] if 0 <= snap.phase < len(MD_PHASES) else f"P{snap.phase}"

        # 3. Collect public hand visibility from HandCardManager
        opp_public_hand_cids: List[int] = []
        near_hand_cids: List[int] = []
        hcm = dc.try_get("handCardManager")
        if isinstance(hcm, OwnedRef):
            nh = hcm.try_get("nearHandInfoList")
            if isinstance(nh, OwnedRef):
                for hi in nh.as_list(100):
                    if isinstance(hi, OwnedRef):
                        mrk = hi.try_get("m_Mrk", 0)
                        if isinstance(mrk, int) and mrk > 0:
                            near_hand_cids.append(mrk)
            fh = hcm.try_get("farHandInfoList")
            if isinstance(fh, OwnedRef):
                for hi in fh.as_list(100):
                    if isinstance(hi, OwnedRef):
                        if hi.try_get("m_IsHide") is False:
                            mrk = hi.try_get("m_Mrk", 0)
                            if isinstance(mrk, int) and mrk > 0:
                                opp_public_hand_cids.append(mrk)

        # 4. Read UI CardRoots (for live battle position, linkNum, attackReady, cardDisabled, etc.)
        roots_by_uid: Dict[int, Dict[str, Any]] = {}
        if isinstance(g, OwnedRef):
            croots = g.try_get("cardRoots")
            if isinstance(croots, OwnedRef):
                for cr in croots.as_list(300):
                    if not isinstance(cr, OwnedRef):
                        continue
                    uid = cr.try_get("uniqueId", 0)
                    if not isinstance(uid, int) or uid <= 0:
                        continue
                    loc = cr.try_get("cardLocator")
                    place = loc.try_get("cardPlace") if isinstance(loc, OwnedRef) else None
                    pos_id = place.try_get("position", -1) if isinstance(place, OwnedRef) else cr.try_get("position", -1)
                    roots_by_uid[uid] = {
                        "team": cr.try_get("team", 0),
                        "pos_id": pos_id if isinstance(pos_id, int) else -1,
                        "index": cr.try_get("index", 0),
                        "is_face": bool(cr.try_get("isFace", True)),
                        "is_attack": bool(cr.try_get("isAttack", True)),
                        "cid": cr.try_get("cardId", 0),
                        "atk": cr.try_get("m_Atk", 0),
                        "def": cr.try_get("m_Def", 0),
                        "org_atk": cr.try_get("orgAtk", 0),
                        "org_def": cr.try_get("orgDef", 0),
                        "level": cr.try_get("m_Level", 0),
                        "rank": cr.try_get("m_Rank", 0),
                        "link_num": cr.try_get("linkNum", 0),
                        "disabled": bool(cr.try_get("cardDisabled", False)),
                        "attack_ready": bool(cr.try_get("attackReady", False)),
                    }

        # 5. Read CardPlaces counts as baseline
        places = field_obj.try_get("cardPlaces")
        if isinstance(places, OwnedRef):
            for p in places.as_list(100):
                if not isinstance(p, OwnedRef):
                    continue
                t = p.try_get("team")
                pos = p.try_get("position")
                cnt = p.try_get("localCardNum")
                if not (isinstance(t, int) and t in (0, 1) and isinstance(pos, int) and isinstance(cnt, int)):
                    continue
                rel = 0 if t == my_team else 1
                if pos == POS_DECK:
                    snap.boards[rel].deck_count = cnt
                elif pos == POS_EXTRA:
                    snap.boards[rel].extra_count = cnt
                elif pos == POS_GRAVE:
                    snap.boards[rel].grave_count = cnt
                elif pos == POS_EXCLUDE:
                    snap.boards[rel].removed_count = cnt
                elif pos == POS_HAND:
                    snap.boards[rel].hand_count = cnt

        # 6. Read unified Engine.s_instance (pvpWork / threadWork)
        eng = ctx.get_class("YgomGame.Duel.Engine").try_get("s_instance")
        if isinstance(eng, OwnedRef):
            snap.is_online = bool(eng.try_get("isOnlineMode", False))
            gm = eng.try_get("gameMode", 0)
            snap.game_mode = gm if isinstance(gm, int) else 0

        work, work_mode = self._get_engine_work(eng)
        snap.work_mode = work_mode

        if isinstance(work, OwnedRef):
            w_tl = work.try_get("TimeLeft")
            w_tt = work.try_get("TimeTotal")
            if isinstance(w_tl, (int, float)) and w_tl > 0 and snap.time_left == 0:
                snap.time_left = int(w_tl)
            if isinstance(w_tt, (int, float)) and w_tt > 0 and snap.time_total == 0:
                snap.time_total = int(w_tt)

        pos_cells: Dict[Tuple[int, int], Dict[str, Any]] = {}  # (raw_player, pos_id) -> info
        all_cards_by_uid: Dict[int, CardSnapshot] = {}
        pos_mask_dict: Dict[str, int] = {}

        if isinstance(work, OwnedRef):
            ed = work.try_get("currentEngineData")
            if isinstance(ed, OwnedRef):
                # posMask dictionary
                pm = ed.try_get("posMask")
                if isinstance(pm, OwnedRef):
                    for k, v in pm.as_dict(200).items():
                        if isinstance(k, str) and isinstance(v, int):
                            pos_mask_dict[k] = v

                # duelInfo
                di = ed.try_get("duelInfo")
                if isinstance(di, OwnedRef):
                    nturn = di.try_get("nTurnNum")
                    if isinstance(nturn, int) and nturn >= 0:
                        snap.turn = nturn + 1
                    nphase = di.try_get("nCurrentPhase")
                    if isinstance(nphase, int) and 0 <= nphase < len(MD_PHASES):
                        snap.phase = nphase
                        snap.phase_name = MD_PHASES[nphase]
                    wtn = di.try_get("bWhichTurnNow")
                    if isinstance(wtn, int) and wtn in (0, 1):
                        snap.turn_player = 0 if wtn == my_team else 1
                    mp = di.try_get("nMovablePhase", 0)
                    if isinstance(mp, int):
                        snap.movable_phases = decode_movable_phases(mp)
                    ns = di.try_get("nCurrentStep", 0)
                    if isinstance(ns, int):
                        snap.battle_step = ns
                    nds = di.try_get("nCurrentDmgStep", 0)
                    if isinstance(nds, int):
                        snap.damage_step = nds

                    # playerInfo[0..1] (ThreadDuelInfo) OR flat arrays nLP/nDoPutMonst/bDoSummon/bDoSpSummon (PvpDuelInfo)
                    pinfo = di.try_get("playerInfo")
                    if isinstance(pinfo, OwnedRef):
                        for raw_p, pi in enumerate(pinfo.as_array(2)):
                            if not isinstance(pi, OwnedRef):
                                continue
                            rel = 0 if raw_p == my_team else 1
                            lp_val = pi.try_get("LP")
                            if isinstance(lp_val, int) and lp_val >= 0:
                                snap.lp[rel] = lp_val
                            dpm = pi.try_get("DoPutMonst", 0)
                            snap.boards[rel].do_put_monst = int(dpm) if isinstance(dpm, (int, bool)) else 0
                            snap.boards[rel].do_summon = bool(pi.try_get("DoSummon", False))
                            snap.boards[rel].do_sp_summon = bool(pi.try_get("DoSpSummon", False))
                    else:
                        n_lp = di.try_get("nLP")
                        n_dpm = di.try_get("nDoPutMonst")
                        b_sum = di.try_get("bDoSummon")
                        b_sp = di.try_get("bDoSpSummon")
                        lp_arr = n_lp.as_array(2) if isinstance(n_lp, OwnedRef) else []
                        dpm_arr = n_dpm.as_array(2) if isinstance(n_dpm, OwnedRef) else []
                        sum_arr = b_sum.as_array(2) if isinstance(b_sum, OwnedRef) else []
                        sp_arr = b_sp.as_array(2) if isinstance(b_sp, OwnedRef) else []
                        for raw_p in (0, 1):
                            rel = 0 if raw_p == my_team else 1
                            if raw_p < len(lp_arr) and isinstance(lp_arr[raw_p], int) and lp_arr[raw_p] >= 0:
                                snap.lp[rel] = lp_arr[raw_p]
                            if raw_p < len(dpm_arr) and isinstance(dpm_arr[raw_p], (int, bool)):
                                snap.boards[rel].do_put_monst = int(dpm_arr[raw_p])
                            if raw_p < len(sum_arr):
                                snap.boards[rel].do_summon = bool(sum_arr[raw_p])
                            if raw_p < len(sp_arr):
                                snap.boards[rel].do_sp_summon = bool(sp_arr[raw_p])

                    # duelInfo.Pos (flat array of 38 = 2 * 19)
                    pos_arr = di.try_get("Pos")
                    if isinstance(pos_arr, OwnedRef):
                        arr = pos_arr.as_array(40)
                        stride = len(arr) // 2 if len(arr) >= 38 else 19
                        for idx, cell in enumerate(arr):
                            if not isinstance(cell, OwnedRef):
                                continue
                            raw_p = idx // stride
                            pos_id = idx % stride
                            if raw_p not in (0, 1):
                                continue
                            cnum = cell.try_get("wCardNum", 0)
                            cbit = cell.try_get("nComBit", 0)
                            ov = cell.try_any("wOverlayNum", "bOverlayNum", default=0)
                            fight = cell.try_any("bFightable", "Fightable", default=False)
                            avail = bool(cell.try_get("bZoneAvailable", False))
                            pos_cells[(raw_p, pos_id)] = {
                                "wCardNum": cnum if isinstance(cnum, int) else 0,
                                "nComBit": cbit if isinstance(cbit, int) else 0,
                                "overlay": ov if isinstance(ov, int) else 0,
                                "fightable": bool(fight),
                                "zone_available": avail,
                                "text_id": cell.try_get("nComBitTextId", 0),
                            }
                            rel = 0 if raw_p == my_team else 1
                            if isinstance(cnum, int) and cnum >= 0:
                                if pos_id == POS_DECK:
                                    snap.boards[rel].deck_count = cnum
                                elif pos_id == POS_HAND:
                                    snap.boards[rel].hand_count = cnum
                                elif pos_id == POS_EXTRA:
                                    snap.boards[rel].extra_count = cnum
                                elif pos_id == POS_GRAVE:
                                    snap.boards[rel].grave_count = cnum
                                elif pos_id == POS_EXCLUDE:
                                    snap.boards[rel].removed_count = cnum

                # uidBases: authoritative per-card positions, stats, and legal command bitmasks!
                ub = ed.try_get("uidBases")
                if isinstance(ub, OwnedRef):
                    if "[" in ub.class_name():
                        u_items = ub.as_array(400)
                    elif "List" in ub.class_name():
                        u_items = ub.as_list(400)
                    else:
                        u_items = list(ub.as_dict(400).values())

                    opp_pub_pool = list(opp_public_hand_cids)
                    # Group Monster Zone entries by (rel, pos_id) so Xyz materials never overwrite the top Xyz monster
                    mzone_groups: Dict[Tuple[int, int], List[Tuple[int, CardSnapshot, bool, bool]]] = {}
                    for u in u_items:
                        if not isinstance(u, OwnedRef):
                            continue
                        wuid = u.try_get("wUid", 0)
                        if not isinstance(wuid, int) or wuid <= 0:
                            continue
                        npos = u.try_get("nPos", 0)
                        if not isinstance(npos, int):
                            continue
                        raw_p = npos & 0xFF
                        pos_id = (npos >> 8) & 0xFF
                        slot_idx = (npos >> 16) & 0xFF
                        if raw_p not in (0, 1):
                            continue
                        rel = 0 if raw_p == my_team else 1

                        is_face = bool(u.try_get("isFace", False))
                        is_turn = bool(u.try_get("isTurn", False))
                        ncom = u.try_get("nCom", 0)
                        ncom = ncom if isinstance(ncom, int) else 0
                        ncom_tid = u.try_get("nComTextId", 0)
                        ncom_tid = ncom_tid if isinstance(ncom_tid, int) else 0

                        prop = u.try_get("stProp")
                        bval = u.try_get("stBasicVal")
                        raw_cid = 0
                        owner_raw = raw_p
                        disabled = False
                        if isinstance(prop, OwnedRef):
                            c = prop.try_get("CardID", 0)
                            if isinstance(c, int) and c > 0:
                                raw_cid = c
                            o = prop.try_get("Owner", raw_p)
                            if isinstance(o, int) and o in (0, 1):
                                owner_raw = o
                            disabled = bool(prop.try_get("Disabled", False))
                        atk = defense = org_atk = org_def = level = rank = 0
                        if isinstance(bval, OwnedRef):
                            if raw_cid == 0:
                                c = bval.try_get("CardID", 0)
                                if isinstance(c, int) and c > 0:
                                    raw_cid = c
                            atk = int(bval.try_get("Atk", 0) or 0)
                            defense = int(bval.try_get("Def", 0) or 0)
                            org_atk = int(bval.try_get("OrgAtk", 0) or 0)
                            org_def = int(bval.try_get("OrgDef", 0) or 0)
                            level = int(bval.try_get("Level", 0) or 0)
                            rank = int(bval.try_get("Rank", 0) or 0)

                        # Enforce public visibility boundary!
                        is_public = False
                        if rel == 0:
                            # Local player can see own hand, field, extra, grave, banished; skip main deck order
                            visible_cid = raw_cid if pos_id != POS_DECK else 0
                        else:
                            if pos_id in (POS_GRAVE, POS_EXCLUDE):
                                visible_cid = raw_cid if is_face else 0
                                is_public = is_face
                            elif POS_MZONE_START <= pos_id <= POS_FIELD:
                                visible_cid = raw_cid if is_face else 0
                                is_public = is_face
                            elif pos_id == POS_EXTRA:
                                visible_cid = raw_cid if is_face else 0
                                is_public = is_face
                            elif pos_id == POS_HAND:
                                if raw_cid in opp_pub_pool:
                                    opp_pub_pool.remove(raw_cid)
                                    visible_cid = raw_cid
                                    is_public = True
                                else:
                                    visible_cid = 0
                            else:
                                visible_cid = 0

                        # Cross-enrich with CardRoot if on field
                        root_info = roots_by_uid.get(wuid)
                        link_num = 0
                        attack_ready = False
                        is_attack = not is_turn
                        if root_info:
                            is_attack = bool(root_info["is_attack"])
                            link_num = int(root_info["link_num"] or 0)
                            attack_ready = bool(root_info["attack_ready"])
                            if root_info["disabled"]:
                                disabled = True
                            if root_info["atk"] or root_info["org_atk"]:
                                atk = int(root_info["atk"] or 0)
                                org_atk = int(root_info["org_atk"] or 0)
                            if root_info["def"] or root_info["org_def"]:
                                defense = int(root_info["def"] or 0)
                                org_def = int(root_info["org_def"] or 0)
                            if root_info["level"]:
                                level = int(root_info["level"] or 0)
                            if root_info["rank"]:
                                rank = int(root_info["rank"] or 0)

                        # Overlay count from duelInfo.Pos for monster zones
                        ov_cnt = 0
                        if POS_MZONE_START <= pos_id <= POS_EMZ_RIGHT:
                            pc = pos_cells.get((raw_p, pos_id))
                            if pc:
                                ov_cnt = pc["overlay"]

                        card = CardSnapshot(
                            uid=wuid,
                            cid=visible_cid,
                            owner=0 if owner_raw == my_team else 1,
                            controller=rel,
                            pos_id=pos_id,
                            index=slot_idx,
                            face_up=is_face,
                            is_attack=is_attack,
                            is_turn=is_turn,
                            atk=atk,
                            defense=defense,
                            org_atk=org_atk,
                            org_def=org_def,
                            level=level,
                            rank=rank,
                            link_num=link_num,
                            disabled=disabled,
                            attack_ready=attack_ready,
                            is_public=is_public,
                            overlay_count=ov_cnt,
                            commands=decode_cmd_bits(ncom),
                            command_mask=ncom,
                            command_text_id=ncom_tid,
                        )
                        all_cards_by_uid[wuid] = card

                        board = snap.boards[rel]
                        if POS_MZONE_START <= pos_id <= POS_EMZ_RIGHT:
                            in_roots = root_info is not None
                            in_roots_pos = in_roots and (root_info.get("pos_id") == pos_id)
                            mzone_groups.setdefault((rel, pos_id), []).append(
                                (slot_idx, card, in_roots, in_roots_pos)
                            )
                        elif POS_SZONE_START <= pos_id <= POS_FIELD:
                            board.szone[pos_id] = card
                        elif pos_id == POS_HAND:
                            board.hand.append(card)
                        elif pos_id == POS_GRAVE:
                            board.grave.append(card)
                        elif pos_id == POS_EXCLUDE:
                            board.removed.append(card)
                        elif pos_id == POS_EXTRA:
                            board.extra.append(card)

                    # Resolve Monster Zone stacks: pick top monster and attach remaining cards as overlay_cids
                    for (rel, pos_id), entries in mzone_groups.items():
                        if len(entries) == 1:
                            snap.boards[rel].mzone[pos_id] = entries[0][1]
                            continue

                        def _mzone_top_key(
                            item: Tuple[int, CardSnapshot, bool, bool]
                        ) -> Tuple[int, int, int, int, int]:
                            s_idx, c, in_r, in_r_pos = item
                            is_xyz = 1 if c.rank > 0 else 0
                            if not is_xyz and c.cid > 0:
                                ci = self.db.get_by_cid(c.cid)
                                if ci and (ci.type & TYPE_XYZ):
                                    is_xyz = 1
                            has_cmd = 1 if (c.command_mask & ~0x2) else (1 if c.command_mask else 0)
                            return (
                                1 if in_r_pos else 0,
                                1 if in_r else 0,
                                is_xyz,
                                has_cmd,
                                s_idx,
                            )

                        top_entry = max(entries, key=_mzone_top_key)
                        top_card = top_entry[1]
                        others = sorted(
                            (e for e in entries if e is not top_entry),
                            key=lambda e: e[0],
                        )
                        ov_cids: List[int] = []
                        for _, mat_card, _, _ in others:
                            mat_card.overlay_count = 0
                            if mat_card.cid > 0:
                                ov_cids.append(mat_card.cid)
                        top_card.overlay_cids = ov_cids
                        if top_card.overlay_count < len(ov_cids):
                            top_card.overlay_count = len(ov_cids)
                        snap.boards[rel].mzone[pos_id] = top_card

        # Sort ordered lists by slot index
        for b in snap.boards:
            b.hand.sort(key=lambda c: c.index)
            b.grave.sort(key=lambda c: c.index)
            b.removed.sort(key=lambda c: c.index)
            b.extra.sort(key=lambda c: c.index)
            if b.hand and b.hand_count < len(b.hand):
                b.hand_count = len(b.hand)
            if b.grave and b.grave_count < len(b.grave):
                b.grave_count = len(b.grave)
            if b.removed and b.removed_count < len(b.removed):
                b.removed_count = len(b.removed)
            if b.extra and b.extra_count < len(b.extra):
                b.extra_count = len(b.extra)

        # Fallback: if uidBases had no hand cards yet (early duel intro), populate from nearHandInfoList
        if not snap.boards[0].hand and near_hand_cids:
            for idx, cid in enumerate(near_hand_cids):
                snap.boards[0].hand.append(
                    CardSnapshot(uid=0, cid=cid, owner=0, controller=0, pos_id=POS_HAND, index=idx)
                )
            snap.boards[0].hand_count = len(snap.boards[0].hand)

        # 7. Read ChainManager (if active chain)
        snap.chain_stack = self._read_chain_stack(w, my_team)

        # 8. Read DuelLog tail
        snap.log_size, snap.recent_events = self._read_duel_log(hud, my_team)

        # 9. Build PendingPrompt & needs_action
        snap.prompt = self._build_prompt(
            snap=snap,
            dc=dc,
            w=w,
            hud=hud,
            work=work,
            my_team=my_team,
            all_cards=all_cards_by_uid,
            pos_cells=pos_cells,
            pos_mask=pos_mask_dict,
        )
        if snap.prompt and not snap.inputting and snap.prompt.kind not in ("DRAW_PHASE", "DUEL_END"):
            snap.prompt = None
        snap.needs_action = snap.prompt is not None
        return snap

    def _read_chain_stack(self, w: OwnedRef, my_team: int) -> List[Dict[str, Any]]:
        cm = w.try_get("chainManager")
        if not isinstance(cm, OwnedRef):
            return []
        out: List[Dict[str, Any]] = []
        # Verified live field on YgomGame.Duel.DuelChainManager: m_ChainSpotDataList
        for fn in ("m_ChainSpotDataList", "chainStack", "chainList", "m_ChainStack", "m_ChainList", "chainSpots"):
            lst = cm.try_get(fn)
            if not isinstance(lst, OwnedRef):
                continue
            items = lst.as_list(30) if "List" in lst.class_name() else lst.as_array(30)
            for idx, item in enumerate(items, 1):
                if not isinstance(item, OwnedRef):
                    continue
                cid = item.try_any("cardid", "cardId", "cardID", "mrk", "m_CardID", default=0)
                team = item.try_any("player", "team", "owner", default=0)
                cnum = item.try_any("chainnum", "chainNum", default=idx)
                pos = item.try_get("position", -1)
                if isinstance(cid, int) and cid > 0:
                    out.append(
                        {
                            "ct": cnum if isinstance(cnum, int) and cnum > 0 else idx,
                            "cid": cid,
                            "name": self.db.name_by_cid(cid),
                            "controller": 0 if team == my_team else 1,
                            "pos_id": pos if isinstance(pos, int) else -1,
                        }
                    )
            if out:
                out.sort(key=lambda x: x["ct"])
                break
        return out

    def _read_duel_log(self, hud: Optional[OwnedRef], my_team: int) -> Tuple[int, List[str]]:
        if not isinstance(hud, OwnedRef):
            return 0, []
        log = hud.try_get("duellog")
        if not isinstance(log, OwnedRef):
            return 0, []
        blist = log.try_get("m_LogBaseItemList")
        if not isinstance(blist, OwnedRef):
            return 0, []
        size = blist.try_get("_size", 0)
        if not isinstance(size, int) or size <= 0:
            return 0, []
        items_arr = blist.try_get("_items")
        if not isinstance(items_arr, OwnedRef):
            return size, []

        # Read last 14 log base items (labels & data indices)
        events: List[str] = []
        start = max(0, size - 14)
        show_cards = log.try_get("m_DataList_ShowCardName")
        show_phases = log.try_get("m_DataList_ShowPhase")
        show_chains = log.try_get("m_DataList_ShowChain")

        cards_items = show_cards.as_list(500) if isinstance(show_cards, OwnedRef) else []
        phases_items = show_phases.as_list(200) if isinstance(show_phases, OwnedRef) else []
        chains_items = show_chains.as_list(200) if isinstance(show_chains, OwnedRef) else []

        for i in range(start, size):
            try:
                it = items_arr.at(i)
            except Exception:
                continue
            if not isinstance(it, OwnedRef):
                continue
            label = it.try_get("loglabel")
            didx = it.try_get("dataindex", -1)
            if not isinstance(didx, int) or didx < 0:
                continue
            if label == "ShowChain" and didx < len(chains_items):
                ch = chains_items[didx]
                if isinstance(ch, OwnedRef):
                    cid = ch.try_get("cardid", 0)
                    cnum = ch.try_get("chainnum", 0)
                    is_mine = bool(ch.try_get("team", False))
                    if isinstance(cid, int) and cid > 0:
                        events.append(f"C{cnum}:{tr('board.side_me') if is_mine else tr('board.side_opponent')}·{self.db.name_by_cid(cid)}")
            elif label == "ShowCardName" and didx < len(cards_items):
                cn = cards_items[didx]
                if isinstance(cn, OwnedRef):
                    cid = cn.try_get("cardid", 0)
                    is_mine = bool(cn.try_get("team", False))
                    is_cost = bool(cn.try_get("isCost", False))
                    if isinstance(cid, int) and cid > 0:
                        tag = "(Cost)" if is_cost else ""
                        events.append(f"{tr('board.side_me') if is_mine else tr('board.side_opponent')}:{self.db.name_by_cid(cid)}{tag}")
            elif label == "ShowPhase" and didx < len(phases_items):
                ph = phases_items[didx]
                if isinstance(ph, OwnedRef):
                    pid = ph.try_get("phase", -1)
                    if isinstance(pid, int) and pid in MD_PHASE_LABELS:
                        events.append(f"[{MD_PHASE_LABELS[pid]}]")
        # Deduplicate consecutive identical card mentions
        dedup: List[str] = []
        for e in events:
            if not dedup or dedup[-1] != e:
                dedup.append(e)
        return size, dedup[-6:]

    def _decode_log_entry(
        self,
        label: int,
        didx: int,
        my_team: int,
        show_cards: Any,
        show_actions: Any,
        show_turns: Any,
        show_phases: Any,
        show_chains: Any,
        show_texts: Any,
    ) -> Optional[str]:
        # LogLabel enum in YgomGame.Duel.DuelLogController (we decode conservatively without assuming indices)
        # Try ShowTurn / ShowPhase / ShowAction / ShowChain / ShowCardName if matching list has entry at didx
        # Note: exact enum mapping will be verified live; for now keep concise fallback
        return None

    def _build_prompt(
        self,
        snap: DuelSnapshot,
        dc: OwnedRef,
        w: OwnedRef,
        hud: Optional[OwnedRef],
        work: Optional[OwnedRef],
        my_team: int,
        all_cards: Dict[int, CardSnapshot],
        pos_cells: Dict[Tuple[int, int], Dict[str, Any]],
        pos_mask: Dict[str, int],
    ) -> Optional[PendingPrompt]:
        if snap.duel_over:
            deo = dc.try_get("duelEndOperation")
            if (
                isinstance(deo, OwnedRef)
                and deo.try_get("step") == 8
                and not bool(deo.try_get("finished", True))
            ):
                mobj = deo.try_get("msgObj")
                if isinstance(mobj, OwnedRef) and self._btn_visible_on_screen(mobj.try_get("nextButton")):
                    res_i = deo.try_get("resultType", 0)
                    fin_i = deo.try_get("finishType", 0)
                    res_map = {1: tr("prompt.win"), 2: tr("prompt.lose"), 3: tr("prompt.draw")}
                    res_lbl = res_map.get(res_i, tr("prompt.ended", res_i=res_i))
                    mt = mobj.try_get("messageText")
                    reason = mt.try_any("m_text", "text", default="") if isinstance(mt, OwnedRef) else ""
                    reason = " ".join(str(reason).split()) if isinstance(reason, str) else ""
                    nbt = mobj.try_get("nextButtonText")
                    next_lbl = nbt.try_any("m_text", "text", default="") if isinstance(nbt, OwnedRef) else ""
                    next_lbl = (" ".join(str(next_lbl).split()) if isinstance(next_lbl, str) else "") or tr("prompt.confirm")
                    opts: List[PromptOption] = [
                        PromptOption(index=0, action_type="duel_end_next", label=next_lbl, meta={"duel_end": "next"})
                    ]
                    if bool(deo.try_get("isShowRetry", False)) and self._btn_visible_on_screen(mobj.try_get("retryButton")):
                        opts.append(
                            PromptOption(index=1, action_type="duel_end_retry", label=tr("prompt.retry"), meta={"duel_end": "retry"})
                        )
                    summary = tr("prompt.duel_ended", res_lbl=res_lbl) + (f" ({reason})" if reason else "")
                    return PendingPrompt(
                        signature=f"DUEL_END:{snap.turn}:{res_i}:{fin_i}:{len(opts)}",
                        kind="DUEL_END",
                        act_type=0,
                        act_type_name="DuelEnd",
                        summary=summary,
                        cancelable=False,
                        options=opts,
                        raw_data={"result_type": res_i, "finish_type": fin_i, "reason": reason},
                    )
            return None

        act = snap.current_act_type
        act_name = snap.current_act_type_name

        # Check CommandOperation (zone placement)
        cmd_op = w.try_get("commandOperation")
        cmd_active = bool(cmd_op.try_get("activate", False)) if isinstance(cmd_op, OwnedRef) else False
        # Check Location selection (via selectStandOperation OR commandOperation)
        stand_op = w.try_get("selectStandOperation")
        stand_active = bool(stand_op.try_get("activate", False)) if isinstance(stand_op, OwnedRef) else False
        stand_dec_cmd = bool(stand_op.try_get("decideCommand", False)) if isinstance(stand_op, OwnedRef) else False
        stand_dec_loc = bool(stand_op.try_get("decideLocation", False)) if isinstance(stand_op, OwnedRef) else False

        cmd_dec_cmd = bool(cmd_op.try_get("decideCommand", False)) if isinstance(cmd_op, OwnedRef) else False
        cmd_dec_loc = bool(cmd_op.try_get("decideLocation", False)) if isinstance(cmd_op, OwnedRef) else False

        stand_place = stand_active and stand_dec_cmd and not stand_dec_loc
        cmd_place = cmd_active and cmd_dec_cmd and not cmd_dec_loc

        if stand_place or cmd_place or act == 7:
            active_op = stand_op if stand_place else (cmd_op if cmd_place else (stand_op if stand_active else cmd_op))
            cid = active_op.try_get("cardID", 0) if isinstance(active_op, OwnedRef) else 0
            cid = cid if isinstance(cid, int) else 0
            player = active_op.try_get("player", my_team) if isinstance(active_op, OwnedRef) else my_team
            idx = active_op.try_get("index", 0) if isinstance(active_op, OwnedRef) else 0
            if active_op is stand_op:
                tcmd_name = "SummonSp"
                tcmd = 2
            else:
                tcmd = active_op.try_get("targetCommand", 0) if isinstance(active_op, OwnedRef) else 0
                tcmd_name = CMD_BITS[tcmd] if isinstance(tcmd, int) and 0 <= tcmd < len(CMD_BITS) else str(tcmd)

            opts: List[PromptOption] = []
            # Primary source: ZoneIconController.availableList (exact glowing slots in both normal & effect SpSummon)
            zi = active_op.try_get("zoneIcon") if isinstance(active_op, OwnedRef) else None
            av = zi.try_get("availableList") if isinstance(zi, OwnedRef) else None
            if isinstance(av, OwnedRef):
                cnt = av.try_get("_count", 0)
                entries_ref = av.try_get("_entries")
                entries = entries_ref.as_array(cnt) if isinstance(entries_ref, OwnedRef) and isinstance(cnt, int) else []
                found_slots: List[Tuple[int, int]] = []
                for e in entries:
                    if not isinstance(e, OwnedRef):
                        continue
                    pk = e.try_get("key")
                    inner = e.try_get("value")
                    if not isinstance(pk, int) or not isinstance(inner, OwnedRef):
                        continue
                    icnt = inner.try_get("_count", 0)
                    ients_ref = inner.try_get("_entries")
                    ients = ients_ref.as_array(icnt) if isinstance(ients_ref, OwnedRef) and isinstance(icnt, int) else []
                    for ie in ients:
                        if not isinstance(ie, OwnedRef):
                            continue
                        pos_k = ie.try_get("key")
                        info_obj = ie.try_get("value")
                        if isinstance(pos_k, int) and isinstance(info_obj, OwnedRef) and bool(info_obj.try_get("available", False)):
                            found_slots.append((pk, pos_k))
                found_slots.sort(key=lambda t: (0 if t[0] == my_team else 1, t[1]))
                for pk, pos_k in found_slots:
                    is_mine = pk == my_team
                    lbl = pos_short_label(pos_k, is_mine=is_mine)
                    opts.append(
                        PromptOption(
                            index=len(opts),
                            action_type="place",
                            label=tr("prompt.place", zone=lbl),
                            cid=cid,
                            pos_id=pos_k,
                            meta={"target_cmd": tcmd_name, "is_mine": is_mine},
                        )
                    )

            mask = 0
            key = f"{player} {idx} {tcmd}"
            if not opts:
                mask = pos_mask.get(key, 0)
                if mask == 0 and pos_mask:
                    for mk, mv in pos_mask.items():
                        parts = mk.split()
                        if len(parts) == 3 and parts[0] == str(player) and parts[2] == str(tcmd) and mv > 0:
                            mask = mv
                            break
                slots = decode_pos_mask(mask, is_mine=(player == my_team))
                opts = [
                    PromptOption(
                        index=i,
                        action_type="place",
                        label=tr("prompt.place", zone=s["label"]),
                        cid=cid,
                        pos_id=int(s["pos_id"]),
                        meta={"pos_mask": mask, "target_cmd": tcmd_name, "is_mine": (player == my_team)},
                    )
                    for i, s in enumerate(slots)
                ]

            cname = self.db.name_by_cid(cid) if cid > 0 else tr("prompt.card")
            if not opts:
                # Transient placement teardown frame (decideLocation not yet cleared while valid slots are empty)
                pass
            else:
                slots_sig = ",".join(f"{int(o.meta.get('is_mine', True))}:{o.pos_id}" for o in opts)
                sig = f"PLACE:{snap.turn}:{snap.phase}:bs{snap.battle_step}ds{snap.damage_step}:{cid}:{tcmd}:{slots_sig}:{mask}"
                return PendingPrompt(
                    signature=sig,
                    kind="SELECT_PLACE",
                    act_type=act,
                    act_type_name=act_name,
                    summary=tr("prompt.choose_zone", cname=cname, tcmd_name=CMD_BIT_LABELS.get(tcmd_name, tcmd_name)),
                    trigger_cid=cid,
                    cancelable=(not stand_place),
                    options=opts,
                    raw_data={"pos_mask": mask, "key": key, "target_command": tcmd_name},
                )

        # Check SelectStandOperation (ATK/DEF battle position popup via CardCommandEx)
        stand_op = w.try_get("selectStandOperation")
        stand_cc = stand_op.try_get("cardCommandEx") if isinstance(stand_op, OwnedRef) else None
        stand_open = bool(stand_cc.try_get("opening", False)) if isinstance(stand_cc, OwnedRef) else False
        if stand_open and isinstance(stand_cc, OwnedRef):
            cid = stand_op.try_get("cardID", 0) if isinstance(stand_op, OwnedRef) else 0
            cid = cid if isinstance(cid, int) else 0
            stand_uid = stand_op.try_any("uniqueID", "uniqueId", "uid", default=0) if isinstance(stand_op, OwnedRef) else 0
            stand_uid = stand_uid if isinstance(stand_uid, int) else 0
            stand_pos = stand_op.try_any("position", "pos", default=-1) if isinstance(stand_op, OwnedRef) else -1
            stand_pos = stand_pos if isinstance(stand_pos, int) else -1
            stand_idx = stand_op.try_get("index", -1) if isinstance(stand_op, OwnedRef) else -1
            stand_idx = stand_idx if isinstance(stand_idx, int) else -1
            cmax = stand_cc.try_get("cmdMax", 0)
            cmax = cmax if isinstance(cmax, int) and cmax > 0 else 0
            btns_ref = stand_cc.try_get("buttons")
            btns_arr = btns_ref.as_array(8) if isinstance(btns_ref, OwnedRef) else []
            s_opts: List[PromptOption] = []
            for bi, cb in enumerate(btns_arr[: cmax or len(btns_arr)]):
                if not isinstance(cb, OwnedRef):
                    continue
                b_obj = cb.try_get("button")
                if not isinstance(b_obj, OwnedRef):
                    continue
                t_obj = cb.try_get("text")
                lbl = t_obj.try_any("m_text", "text", default="") if isinstance(t_obj, OwnedRef) else ""
                cmd_i = cb.try_get("command", bi)
                match_text = ""
                if not isinstance(lbl, str) or not lbl.strip():
                    lbl = tr("prompt.position_option", number=bi + 1)
                    match_text = f"#{bi + 1}"
                else:
                    lbl = " ".join(lbl.split())
                s_opts.append(
                    PromptOption(
                        index=len(s_opts),
                        action_type="position",
                        label=lbl.strip(),
                        cid=cid,
                        meta={"stand_btn_idx": bi, "cmd_val": cmd_i},
                        match_text=match_text,
                    )
                )
            if s_opts:
                cname = self.db.name_by_cid(cid) if cid > 0 else tr("prompt.monster")
                my_mzone_cnt = len(snap.boards[0].mzone)
                sig = (
                    f"STAND:{snap.turn}:{snap.phase}:bs{snap.battle_step}ds{snap.damage_step}:"
                    f"{cid}:{stand_uid}:{stand_pos}:{stand_idx}:mz{my_mzone_cnt}:log{snap.log_size}:{len(s_opts)}"
                )
                return PendingPrompt(
                    signature=sig,
                    kind="SELECT_STAND",
                    act_type=act,
                    act_type_name=act_name,
                    summary=tr("prompt.choose_position", cname=cname),
                    trigger_cid=cid,
                    cancelable=False,
                    options=s_opts,
                    raw_data={
                        "unique_id": stand_uid,
                        "position": stand_pos,
                        "index": stand_idx,
                    },
                )

        # Check manual DrawOperation (cur_view==26, step==4 waiting for user click)
        draw_op = w.try_get("drawOperation")
        if (
            isinstance(draw_op, OwnedRef)
            and not bool(draw_op.try_get("finished", True))
            and not bool(draw_op.try_get("isScreenOperated", False))
            and draw_op.try_get("step") == 4
            and draw_op.try_get("team", my_team) == my_team
        ):
            sig = f"DRAW:{snap.turn}:{snap.phase}:{draw_op.try_get('uniqueID', 0)}"
            return PendingPrompt(
                signature=sig,
                kind="DRAW_PHASE",
                act_type=1,
                act_type_name="DrawPhase",
                summary=tr("prompt.draw_phase"),
                cancelable=False,
                options=[
                    PromptOption(
                        index=0,
                        action_type="draw",
                        label=tr("prompt.draw_card"),
                        pos_id=POS_DECK,
                        meta={"draw_operation": True},
                    )
                ],
            )

        # Check Active Dialog FIRST when an interactive UI dialog is actually showing (e.g. currentViewType==55 RunDialog)
        # Note: ritualDialog and infoDialog are non-blocking info banners shown during field/target selection
        # (e.g. "Select a monster to change its Level." during LockOn). Do NOT let infoDialog shadow LockOn/Selection!
        dlg_text_id = w.try_get("dlgTextId", 0)
        if not isinstance(dlg_text_id, int):
            dlg_text_id = 0
        any_dlg_showing = False
        for dname in ("confirmDialog", "selectDialog", "okDialog", "pullDownDialog", "diceDialog", "coinDialog"):
            dobj = w.try_get(dname)
            if isinstance(dobj, OwnedRef) and bool(dobj.try_get("isShowing", False)):
                any_dlg_showing = True
                break
        if any_dlg_showing:
            dlg_prompt = self._build_dialog_prompt(snap, w, work, act, act_name, my_team, all_cards)
            if dlg_prompt is not None:
                return dlg_prompt

        # Check CardSelectionList / currentListData
        # Note: currentListData and m_IsWaitInput are NOT cleared after a list closes, while compact
        # bottom-bar lists (e.g. discard from hand, listType==10) have m_Open==False but visible y>0 buttons.
        # _is_csl_visible() distinguishes both from closed/off-screen stale lists so act==8 field targets work!
        cur_view = w.try_get("currentViewType", 0)
        cur_view = cur_view if isinstance(cur_view, int) else 0
        csl = hud.try_get("cardSelectionList") if isinstance(hud, OwnedRef) else None
        csl_visible = self._is_csl_visible(csl)

        lst_data = work.try_get("currentListData") if isinstance(work, OwnedRef) else None
        lst_type_i = lst_data.try_get("listType", 0) if isinstance(lst_data, OwnedRef) else 0
        lst_type_i = lst_type_i if isinstance(lst_type_i, int) else 0
        lst_item_max = lst_data.try_get("itemMax", 0) if isinstance(lst_data, OwnedRef) else 0
        lst_item_max = lst_item_max if isinstance(lst_item_max, int) else 0

        list_active = (
            csl_visible
            or (cur_view == 56 and lst_type_i > 0 and lst_item_max > 0)
        )
        if list_active:
            return self._build_list_prompt(snap, act, act_name, csl, lst_data, my_team, all_cards)

        # Check field-based target / material / attack-target selection (act==9 LockOn OR act==8 with CSL closed)
        if act in (8, 9):
            trig = w.try_get("prevViewParam2", 0)
            trig = trig if isinstance(trig, int) else 0
            dlg_tid = w.try_any("dlgTextId", "lastDialogTextId", default=0)
            opts: List[PromptOption] = []
            # Sort predictably: my field/hand first, then opponent field
            def _tgt_sort(c: CardSnapshot) -> Tuple[int, int, int]:
                return (c.controller, c.pos_id, c.index)
            for c in sorted(all_cards.values(), key=_tgt_sort):
                if "Decide" in c.commands:
                    zlabel = pos_short_label(c.pos_id, is_mine=(c.controller == 0))
                    if c.controller == 0 and c.pos_id == POS_HAND:
                        zlabel = tr("prompt.hand_slot", index=c.index)
                    cname = self.db.name_by_cid(c.cid) if c.cid > 0 else (tr("prompt.facedown_card") if not c.face_up else tr("prompt.unknown_card"))
                    pos_s = ""
                    if POS_MZONE_START <= c.pos_id <= POS_EMZ_RIGHT:
                        pos_s = f"({tr('board.position_attack') if c.is_attack else tr('board.position_defense')} {c.atk}/{c.defense})" if c.face_up else tr("prompt.facedown_def")
                    elif POS_SZONE_START <= c.pos_id <= POS_FIELD:
                        pos_s = tr("prompt.faceup") if c.face_up else tr("prompt.set")
                    opts.append(
                        PromptOption(
                            index=len(opts),
                            action_type="target",
                            label=f"{zlabel}: {cname}{pos_s}",
                            cid=c.cid,
                            uid=c.uid,
                            pos_id=c.pos_id,
                            slot_index=c.index,
                            meta={"is_mine": (c.controller == 0)},
                        )
                    )
            if opts:
                rd = w.try_get("ritualDialog")
                rd_show = isinstance(rd, OwnedRef) and bool(rd.try_get("isShowing", False))
                rd_rem = rd.try_get("remainNum", 0) if rd_show else 0
                rd_max = rd.try_get("maxNum", 0) if rd_show else 0
                rd_rem = rd_rem if isinstance(rd_rem, int) else 0
                rd_max = rd_max if isinstance(rd_max, int) else 0
                rd_msg = rd.try_get("message", "") if rd_show else ""
                if isinstance(rd_msg, str) and rd_msg.strip():
                    rd_msg = re.sub(r"<[^>]+>", "", rd_msg).strip()
                else:
                    rd_msg = ""

                # Check if HUD cancelButton is visible
                cancelable = False
                confirm_ready = False
                if isinstance(hud, OwnedRef):
                    cbtn = hud.try_get("cancelButton")
                    if isinstance(cbtn, OwnedRef):
                        vp = cbtn.try_get("viewPoints")
                        if isinstance(vp, OwnedRef):
                            arr = vp.as_array(4)
                            if arr and any(
                                isinstance(v, OwnedRef) and (v.try_get("x", 0) or v.try_get("y", 0)) for v in arr
                            ):
                                cancelable = True
                    dbtn = hud.try_get("decisionButton")
                    if (
                        isinstance(dbtn, OwnedRef)
                        and bool(dbtn.try_get("_interactable", False))
                        and self._btn_visible_on_screen(dbtn)
                        and self._component_is_active(dbtn)
                    ):
                        confirm_ready = True

                target_cnt = len(opts)
                if rd_show and rd_msg:
                    summary = tr("prompt.material_need", rd_msg=rd_msg, rd_rem=rd_rem, rd_max=rd_max) if rd_max > 0 else rd_msg
                elif snap.phase == 3 and all(not o.meta.get("is_mine", True) for o in opts):
                    summary = tr("prompt.choose_attack_target")
                else:
                    trig_name = self.db.name_by_cid(trig) if trig > 0 else ""
                    banner = w.try_get("infoDialog")
                    shown = isinstance(banner, OwnedRef) and bool(banner.try_get("isShowing", False))
                    banner_msg = (
                        self._read_tmp_text(banner.try_any("textMessage", "messageText", "message", "text", default=None))
                        if shown
                        else ""
                    )
                    summary = (banner_msg or tr("prompt.choose_target")) + (tr("prompt.effect_of", trig_name=trig_name) if trig_name else "")

                hint_parts: List[str] = []
                if rd_show and (rd_rem > 0 or rd_max > 0):
                    if rd_max > 0:
                        hint_parts.append(tr("prompt.material_left_of", rd_rem=rd_rem, rd_max=rd_max))
                    else:
                        hint_parts.append(tr("prompt.material_left", rd_rem=rd_rem))
                if confirm_ready:
                    hint_parts.append(tr("prompt.requirement_met"))
                    opts.append(
                        PromptOption(
                            index=len(opts),
                            action_type="confirm",
                            label=tr("prompt.confirm_selection"),
                        )
                    )

                if cancelable:
                    opts.append(PromptOption(index=len(opts), action_type="cancel", label=tr("prompt.cancel")))

                uids_sig = ",".join(str(o.uid) for o in opts if o.action_type == "target")
                sig = (
                    f"TARGET:{snap.turn}:{snap.phase}:bs{snap.battle_step}ds{snap.damage_step}:"
                    f"{act}:{trig}:{dlg_tid}:{rd_rem}:{int(confirm_ready)}:{uids_sig}"
                )
                return PendingPrompt(
                    signature=sig,
                    kind="SELECT_TARGET",
                    act_type=act,
                    act_type_name=act_name,
                    summary=summary,
                    hint=tr("common.hint_separator").join(hint_parts),
                    trigger_cid=trig,
                    min_select=1,
                    max_select=max(1, target_cnt) if (rd_rem > 0 or rd_show or confirm_ready) else 1,
                    cancelable=cancelable,
                    options=opts,
                    raw_data={
                        "dlg_text_id": dlg_tid,
                        "ritual_remain": rd_rem,
                        "ritual_max": rd_max,
                        "confirm_ready": confirm_ready,
                    },
                )

        # Fallback Active Dialog check when dlgTextId != 0
        if dlg_text_id != 0:
            dlg_prompt = self._build_dialog_prompt(snap, w, work, act, act_name, my_team, all_cards)
            if dlg_prompt is not None:
                return dlg_prompt

        # Check Timing / Chain / SummonChance / Main / Battle / Draw commands
        if act in (1, 2, 3, 4, 5, 6) or (snap.inputting and snap.input_available):
            return self._build_command_prompt(snap, act, act_name, my_team, all_cards, pos_cells)

        return None

    def _build_list_prompt(
        self,
        snap: DuelSnapshot,
        act: int,
        act_name: str,
        csl: Optional[OwnedRef],
        lst_data: Optional[OwnedRef],
        my_team: int,
        all_cards: Dict[int, CardSnapshot],
    ) -> PendingPrompt:
        list_type_i = 0
        sel_min = 1
        sel_max = 1
        cancelable = False
        title = ""
        is_vertical = False
        is_card_declare = False
        req_param_txt = ""
        cur_param_txt = ""
        count_mode: Any = None
        opts: List[PromptOption] = []

        if isinstance(lst_data, OwnedRef):
            lt = lst_data.try_get("listType", 0)
            if isinstance(lt, int):
                list_type_i = lt
            smin = lst_data.try_get("selMin", 1)
            smax = lst_data.try_get("selMax", 1)
            if isinstance(smin, int) and smin >= 0:
                sel_min = smin
            if isinstance(smax, int) and smax > 0:
                sel_max = smax

        if isinstance(csl, OwnedRef):
            csl_lt = csl.try_get("m_ListType")
            if isinstance(csl_lt, int) and csl_lt > 0:
                list_type_i = csl_lt
            c_min = csl.try_get("m_SelectMinNum")
            c_max = csl.try_get("m_SelectMaxNum")
            if bool(csl.try_get("m_Open", False)) or bool(csl.try_get("m_IsWaitInput", False)) or act == 8:
                if isinstance(c_min, int) and c_min >= 0:
                    sel_min = c_min
                if isinstance(c_max, int) and c_max > 0:
                    sel_max = c_max
            cancelable = bool(csl.try_get("m_Cancable", False))
            is_vertical = bool(csl.try_any("isVerticalScroll", "m_IsVerticalScroll", default=False))

            t = csl.try_get("m_Titlemsg")
            if not isinstance(t, str) or not t.strip():
                t_obj = csl.try_get("m_Title")
                if isinstance(t_obj, OwnedRef):
                    t = t_obj.try_any("m_text", "text", default="")
            if isinstance(t, str) and t.strip():
                title = re.sub(r"<[^>]+>", "", t).strip()

            # Read counter fields only when counter mode is actually active (avoids default "99999" template text)
            count_mode = csl.try_any("currentCountMode", "m_CurrentCountMode", default=0)
            cg = csl.try_get("counterGroup")
            cg_active = False
            if isinstance(cg, OwnedRef):
                # counterGroup is a UnityEngine.GameObject directly (native ptr at +0x10)
                try:
                    cg_native = cg.c.ptr(cg.a + 0x10)
                    cg_active = go_is_active(cg.c, cg_native) if cg_native else False
                except Exception:
                    cg_active = False
            if isinstance(count_mode, int) and count_mode != 0 and cg_active:
                req_ref = csl.try_any("textRequireParam", "m_TextRequireParam", default=None)
                cur_ref = csl.try_any("textCurrentParam", "m_TextCurrentParam", default=None)
                if req_ref is not None and (not isinstance(req_ref, OwnedRef) or self._component_is_active(req_ref)):
                    req_param_txt = self._read_tmp_text(req_ref)
                if cur_ref is not None and (not isinstance(cur_ref, OwnedRef) or self._component_is_active(cur_ref)):
                    cur_param_txt = self._read_tmp_text(cur_ref)

            # Detect CardDeclare via active input field (Konami spelling: m_InputFiled)
            inp_ref = csl.try_any("m_InputFiled", "m_InputField", default=None)
            if isinstance(inp_ref, OwnedRef):
                inp_go = go_from_component(inp_ref.c, inp_ref)
                if inp_go and go_is_active(inp_ref.c, inp_go):
                    is_card_declare = True

        lt_name = LIST_TYPES[list_type_i] if 0 <= list_type_i < len(LIST_TYPES) else f"List#{list_type_i}"
        if lt_name.startswith("SelAll") or (16 <= list_type_i <= 30):
            is_card_declare = True

        # Cap reads at 50 for CardDeclare (10,000+ cards) and 120 for normal lists
        item_cap = 50 if is_card_declare else 120

        # Pre-read currentListData arrays for uid/from enrichment when listIndexForEngine >= 0
        lst_ids: List[Any] = []
        lst_uids: List[Any] = []
        lst_froms: List[Any] = []
        total_item_max = 0
        if isinstance(lst_data, OwnedRef):
            imax = lst_data.try_get("itemMax", 0)
            if isinstance(imax, int) and imax > 0:
                total_item_max = imax
                cap = min(imax, item_cap)
                ids_ref = lst_data.try_get("itemIds")
                uids_ref = lst_data.try_get("itemUids")
                froms_ref = lst_data.try_get("itemFrom")
                lst_ids = ids_ref.as_array(cap) if isinstance(ids_ref, OwnedRef) else []
                lst_uids = uids_ref.as_array(cap) if isinstance(uids_ref, OwnedRef) else []
                lst_froms = froms_ref.as_array(cap) if isinstance(froms_ref, OwnedRef) else []

        def _is_xyz_material_card(card_obj: CardSnapshot) -> bool:
            if POS_MZONE_START <= card_obj.pos_id <= POS_EMZ_RIGHT:
                top_m = snap.boards[card_obj.controller].mzone.get(card_obj.pos_id)
                if top_m is not None and top_m.uid != card_obj.uid:
                    return True
            return False

        def _resolve_zone_hint(
            uid_val: int, cid_val: int, frm_val: int, gd_obj: Optional[OwnedRef] = None
        ) -> Tuple[Optional[CardSnapshot], int, str]:
            """Resolve (card_ref, resolved_cid, zone_prefix) distinguishing controller and Xyz materials."""
            c_ref = all_cards.get(uid_val) if uid_val > 0 else None
            if c_ref is not None:
                res_cid = cid_val if cid_val > 0 else c_ref.cid
                z_lbl = pos_short_label(c_ref.pos_id, is_mine=(c_ref.controller == 0))
                if _is_xyz_material_card(c_ref):
                    return c_ref, res_cid, tr("prompt.zone_material", z_lbl=z_lbl)
                return c_ref, res_cid, f"[{z_lbl}] "

            if cid_val > 0 and not is_card_declare:
                gd_team = gd_obj.try_any("player", "team", default=None) if isinstance(gd_obj, OwnedRef) else None
                want_ctrl: Optional[int] = (
                    (0 if gd_team == my_team else 1)
                    if isinstance(gd_team, int) and gd_team in (0, 1)
                    else None
                )
                ctrls = (want_ctrl,) if want_ctrl is not None else (0, 1)

                # Check Xyz overlay_cids first so materials aren't mislabeled as [我手]/[我墓]
                ov_match: Optional[Tuple[int, int]] = None
                for ctrl in ctrls:
                    for pid_k, mcard in snap.boards[ctrl].mzone.items():
                        if cid_val in mcard.overlay_cids:
                            ov_match = (ctrl, pid_k)
                            break
                    if ov_match is not None:
                        break

                matched_cards: List[CardSnapshot] = []
                for c in all_cards.values():
                    if c.cid != cid_val:
                        continue
                    if want_ctrl is not None and c.controller != want_ctrl:
                        continue
                    if _is_xyz_material_card(c):
                        if ov_match is None:
                            ov_match = (c.controller, c.pos_id)
                        continue
                    matched_cards.append(c)

                title_hints_xyz = any(
                    kw in title for kw in ("素材", "超量", "Xyz", "material", "Material", "取除", "去除")
                )
                if ov_match is not None and (not matched_cards or title_hints_xyz):
                    z_lbl = pos_short_label(ov_match[1], is_mine=(ov_match[0] == 0))
                    return None, cid_val, tr("prompt.zone_material", z_lbl=z_lbl)
                if matched_cards and frm_val < 0:
                    return None, cid_val, tr("prompt.zone_unknown")

            if frm_val >= 0:
                return None, cid_val, f"[from:{frm_val}] "
            return None, cid_val, ""

        # Primary source: CardSelectionList.m_GroupedDataList (always live & exact UI order for both RunList and Selection)
        if isinstance(csl, OwnedRef):
            gdl_ref = csl.try_get("m_GroupedDataList")
            gdl = gdl_ref.as_list(item_cap) if isinstance(gdl_ref, OwnedRef) else []
            field_cids = [g.try_get("cardid", 0) for g in gdl if isinstance(g, OwnedRef) and g.try_get("dataSource", 0) == 1]
            usable = [c for c in sorted(all_cards.values(), key=lambda c: (c.controller, c.pos_id, c.index)) if any(cmd != "Look" for cmd in c.commands)]
            if any("Decide" in c.commands for c in usable):
                usable = [c for c in usable if "Decide" in c.commands]
            pending = {cid: [c.uid for c in usable if c.cid == cid] for cid in set(field_cids)}
            pending = {cid: uids for cid, uids in pending.items() if len(uids) == field_cids.count(cid)}
            for gi, gd in enumerate(gdl):
                if not isinstance(gd, OwnedRef):
                    continue
                cid = gd.try_get("cardid", 0)
                cid = cid if isinstance(cid, int) else 0
                di = gd.try_get("dataindex", gi)
                di = di if isinstance(di, int) else gi
                eng_i = gd.try_get("listIndexForEngine", -1)
                eng_i = eng_i if isinstance(eng_i, int) else -1
                uid = 0
                frm = -1
                if 0 <= eng_i < len(lst_uids) and isinstance(lst_uids[eng_i], int):
                    uid = lst_uids[eng_i]
                if 0 <= eng_i < len(lst_froms) and isinstance(lst_froms[eng_i], int):
                    frm = lst_froms[eng_i]
                if cid <= 0 and 0 <= eng_i < len(lst_ids) and isinstance(lst_ids[eng_i], int):
                    cid = lst_ids[eng_i]
                if uid <= 0:
                    gd_uid = gd.try_any("uniqueid", "uniqueId", "uid", default=0)
                    if isinstance(gd_uid, int) and gd_uid > 0:
                        uid = gd_uid
                if uid <= 0 and 0 <= di < len(lst_uids) and isinstance(lst_uids[di], int) and lst_uids[di] > 0:
                    if di < len(lst_ids) and lst_ids[di] == cid:
                        uid = lst_uids[di]
                        if frm < 0 and di < len(lst_froms) and isinstance(lst_froms[di], int):
                            frm = lst_froms[di]

                if gd.try_get("dataSource", 0) == 1:
                    frm = -1
                    uid = pending[cid].pop(0) if pending.get(cid) else 0

                card_ref, cid, loc_s = _resolve_zone_hint(uid, cid, frm, gd)
                cname = self.db.name_by_cid(cid) if cid > 0 else tr("prompt.item", number=di)
                opts.append(
                    PromptOption(
                        index=len(opts),
                        action_type="select",
                        label=f"{loc_s}{cname}",
                        cid=cid,
                        uid=uid,
                        pos_id=card_ref.pos_id if card_ref else -1,
                        meta={"ui_idx": di, "eng_idx": eng_i, "from": frm,
                              "is_mine": card_ref.controller == 0 if card_ref else None},
                    )
                )

        # Fallback: extract candidate cards from currentListData if m_GroupedDataList was empty
        if not opts and isinstance(lst_data, OwnedRef):
            for i in range(min(item_cap, max(len(lst_ids), len(lst_uids)))):
                cid = lst_ids[i] if i < len(lst_ids) and isinstance(lst_ids[i], int) else 0
                uid = lst_uids[i] if i < len(lst_uids) and isinstance(lst_uids[i], int) else 0
                frm = lst_froms[i] if i < len(lst_froms) and isinstance(lst_froms[i], int) else -1
                card_ref, cid, loc_s = _resolve_zone_hint(uid, cid, frm, None)
                cname = self.db.name_by_cid(cid) if cid > 0 else f"uid#{uid}"
                opts.append(
                    PromptOption(
                        index=i,
                        action_type="select",
                        label=f"{loc_s}{cname}",
                        cid=cid,
                        uid=uid,
                        pos_id=card_ref.pos_id if card_ref else -1,
                        meta={"from": frm,
                              "is_mine": card_ref.controller == 0 if card_ref else None},
                    )
                )

        # Fallback 2: inspect CardSelectionList.candidateCards
        if not opts and isinstance(csl, OwnedRef):
            cand = csl.try_get("candidateCards")
            if isinstance(cand, OwnedRef):
                items = cand.as_list(item_cap) if "List" in cand.class_name() else cand.as_array(item_cap)
                for i, item in enumerate(items):
                    if not isinstance(item, OwnedRef):
                        continue
                    cid = item.try_any("cardId", "mrk", "cardID", default=0)
                    uid = item.try_any("uniqueId", "uid", default=0)
                    cid = cid if isinstance(cid, int) else 0
                    uid = uid if isinstance(uid, int) else 0
                    cname = self.db.name_by_cid(cid) if cid > 0 else tr("prompt.item", number=i)
                    opts.append(PromptOption(index=i, action_type="select", label=cname, cid=cid, uid=uid))

        hint_parts: List[str] = []
        if is_card_declare:
            hint_parts.append(
                tr("prompt.declare_hint")
            )
        if req_param_txt and cur_param_txt:
            hint_parts.append(tr("prompt.count", cur_param_txt=cur_param_txt, req_param_txt=req_param_txt))
        elif req_param_txt:
            hint_parts.append(tr("prompt.need", req_param_txt=req_param_txt))
        elif cur_param_txt:
            hint_parts.append(tr("prompt.current", cur_param_txt=cur_param_txt))
        if sel_min == 0:
            hint_parts.append(tr("prompt.select_none"))

        summary = title or tr("prompt.choose_from_list", lt_name=lt_name)
        raw_sig = (
            f"LIST:{snap.turn}:{snap.phase}:bs{snap.battle_step}ds{snap.damage_step}:"
            f"{act}:{title}:{lt_name}:{sel_min}:{sel_max}:{int(is_card_declare)}:{len(opts)}:"
            + ",".join(str(o.cid or o.uid) for o in opts[:12])
        )
        raw_data: Dict[str, Any] = {
            "title": title,
            "list_type_id": list_type_i,
            "is_card_declare": is_card_declare,
            "is_vertical": is_vertical,
            "total_items": total_item_max or len(opts),
        }
        if req_param_txt:
            raw_data["require_param"] = req_param_txt
        if cur_param_txt:
            raw_data["current_param"] = cur_param_txt
        if count_mode is not None:
            raw_data["count_mode"] = count_mode

        return PendingPrompt(
            signature=hashlib.md5(raw_sig.encode()).hexdigest()[:16],
            kind="SELECT_LIST",
            act_type=act,
            act_type_name=act_name,
            summary=summary,
            hint=tr("common.hint_separator").join(hint_parts),
            list_type=lt_name,
            min_select=sel_min,
            max_select=sel_max,
            cancelable=cancelable,
            options=opts,
            raw_data=raw_data,
        )

    def _build_dialog_prompt(
        self,
        snap: DuelSnapshot,
        w: OwnedRef,
        work: Optional[OwnedRef],
        act: int,
        act_name: str,
        my_team: int,
        all_cards: Dict[int, CardSnapshot],
    ) -> Optional[PendingPrompt]:
        # First detect which UI dialog is visibly showing
        ui_msg = ""
        ui_left = ""
        ui_right = ""
        showing_dlg_name = ""
        showing_dlg_obj: Optional[OwnedRef] = None
        for dname in ("confirmDialog", "selectDialog", "okDialog", "infoDialog", "pullDownDialog", "diceDialog", "coinDialog"):
            dobj = w.try_get(dname)
            if not isinstance(dobj, OwnedRef):
                continue
            if not bool(dobj.try_get("isShowing", False)):
                continue
            showing_dlg_name = dname
            showing_dlg_obj = dobj
            msg_ref = dobj.try_any("textMessage", "messageText", "message", "text", default=None)
            msg = self._read_tmp_text(msg_ref)
            if msg:
                ui_msg = msg
            for attr, target in (("textLeftButton", "left"), ("textRightButton", "right"), ("textButton", "right")):
                bref = dobj.try_get(attr)
                btxt = self._read_tmp_text(bref)
                if btxt:
                    if target == "left":
                        ui_left = btxt
                    else:
                        ui_right = btxt
            break

        dlg = work.try_get("currentDialogData") if isinstance(work, OwnedRef) else None
        dt = dlg.try_get("dlgType", -1) if isinstance(dlg, OwnedRef) else -1
        dt_name = DLG_TYPES[dt] if isinstance(dt, int) and 0 <= dt < len(DLG_TYPES) else ""
        if not showing_dlg_name:
            if not dt_name or dt_name in ("Close", "Update"):
                return None
        elif not dt_name or dt_name in ("Close", "Update"):
            fallback_dt = {
                "infoDialog": "Info",
                "okDialog": "Ok",
                "confirmDialog": "Confirm",
                "selectDialog": "Select",
                "pullDownDialog": "Select",
                "coinDialog": "SelCoin",
                "diceDialog": "SelDice",
            }
            dt_name = fallback_dt.get(showing_dlg_name, "Info")

        if showing_dlg_name == "infoDialog":
            dt_name = "Info"

        text_id = dlg.try_get("textId", 0) if isinstance(dlg, OwnedRef) else 0
        sel_num = dlg.try_any("selNum", "selMax", default=0) if isinstance(dlg, OwnedRef) else 0
        yesno = dlg.try_get("yesno", 0) if isinstance(dlg, OwnedRef) else 0
        pos_mask_summon = dlg.try_get("posMaskSummon", 0) if isinstance(dlg, OwnedRef) else 0
        if not isinstance(pos_mask_summon, int):
            pos_mask_summon = 0

        opts: List[PromptOption] = []
        sel_str_ref = dlg.try_any("selStr", "sel") if isinstance(dlg, OwnedRef) else None
        sel_en_ref = dlg.try_get("selEnable") if isinstance(dlg, OwnedRef) else None
        sel_strs = sel_str_ref.as_array(20) if isinstance(sel_str_ref, OwnedRef) else []
        sel_ens = sel_en_ref.as_array(20) if isinstance(sel_en_ref, OwnedRef) else []

        # Also check selectDialog.infoList for localized Chinese option labels & isEnable flag
        ui_select_items: List[Tuple[int, str, bool]] = []
        sd = w.try_get("selectDialog")
        if isinstance(sd, OwnedRef) and bool(sd.try_get("isShowing", False)):
            ilist = sd.try_get("infoList")
            if isinstance(ilist, OwnedRef):
                for raw_i, item in enumerate(ilist.as_list(20) if "List" in ilist.class_name() else ilist.as_array(20)):
                    if isinstance(item, str) and item.strip():
                        ui_select_items.append((raw_i, re.sub(r"<[^>]+>", "", item).strip(), True))
                    elif isinstance(item, OwnedRef):
                        txt = item.try_any("message", "text", "title", "m_text", default="")
                        en = item.try_get("isEnable", True)
                        en_b = True if en is None else bool(en)
                        if isinstance(txt, str) and txt.strip():
                            ui_select_items.append((raw_i, re.sub(r"<[^>]+>", "", txt).strip(), en_b))

        dialog_kind = ""
        dlg_min_select = 1
        dlg_max_select = 1
        dlg_hints: List[str] = []

        if showing_dlg_name == "confirmDialog":
            dialog_kind = "confirm"
            opts.append(PromptOption(index=0, action_type="dialog", label=ui_right or tr("prompt.yes")))
            opts.append(PromptOption(index=1, action_type="dialog", label=ui_left or tr("prompt.no")))
        elif showing_dlg_name == "okDialog":
            dialog_kind = "ok"
            opts.append(PromptOption(index=0, action_type="dialog", label=ui_right or tr("prompt.confirm")))
        elif showing_dlg_name == "infoDialog":
            dialog_kind = "info"
            opts.append(PromptOption(index=0, action_type="dialog", label=ui_right or tr("prompt.confirm"), meta={"dlg": "info"}))
        elif showing_dlg_name == "selectDialog" and ui_select_items:
            dialog_kind = "select"
            for raw_i, lbl, en_b in ui_select_items:
                if not en_b:
                    continue
                opts.append(
                    PromptOption(index=len(opts), action_type="dialog", label=lbl, meta={"raw_idx": raw_i, "dlg": "select"})
                )
        elif showing_dlg_name == "coinDialog" or dt_name == "SelCoin":
            dialog_kind = "coin"
            cdlg = showing_dlg_obj if showing_dlg_name == "coinDialog" else w.try_get("coinDialog")
            c_sel_num = cdlg.try_any("selectNum", "m_SelectNum", default=0) if isinstance(cdlg, OwnedRef) else 0
            if isinstance(c_sel_num, int) and c_sel_num > 0:
                dlg_max_select = c_sel_num
            elif isinstance(sel_num, int) and sel_num > 0:
                dlg_max_select = sel_num
            clist_ref = cdlg.try_get("coinList") if isinstance(cdlg, OwnedRef) else None
            citems = (
                clist_ref.as_list(16)
                if isinstance(clist_ref, OwnedRef) and "List" in clist_ref.class_name()
                else (clist_ref.as_array(16) if isinstance(clist_ref, OwnedRef) else [])
            )
            default_coin_labels = (tr("prompt.heads"), tr("prompt.tails"))
            for raw_i, cit in enumerate(citems):
                if isinstance(cit, OwnedRef):
                    en = cit.try_any("isEnable", "enable", default=True)
                    if en is False:
                        continue
                    txt = cit.try_any("text", "label", "message", "title", "m_text", "name", default="")
                    lbl = self._read_tmp_text(txt)
                elif isinstance(cit, str):
                    lbl = self._read_tmp_text(cit)
                else:
                    lbl = ""
                if not lbl:
                    lbl = default_coin_labels[raw_i] if raw_i < len(default_coin_labels) else tr(
                        "prompt.coin_option",
                        number=raw_i + 1,
                    )
                opts.append(
                    PromptOption(index=len(opts), action_type="dialog", label=lbl, meta={"raw_idx": raw_i, "dlg": "coin"})
                )
            if not opts:
                opts.append(PromptOption(index=0, action_type="dialog", label=tr("prompt.heads"), meta={"raw_idx": 0, "dlg": "coin"}))
                opts.append(PromptOption(index=1, action_type="dialog", label=tr("prompt.tails"), meta={"raw_idx": 1, "dlg": "coin"}))
        elif showing_dlg_name == "diceDialog" or dt_name == "SelDice":
            dialog_kind = "dice"
            ddlg = showing_dlg_obj if showing_dlg_name == "diceDialog" else w.try_get("diceDialog")
            d_sel_num = ddlg.try_any("selectNum", "m_SelectNum", default=0) if isinstance(ddlg, OwnedRef) else 0
            if isinstance(d_sel_num, int) and d_sel_num > 0:
                dlg_max_select = d_sel_num
            elif isinstance(sel_num, int) and sel_num > 0:
                dlg_max_select = sel_num
            dlist_ref = ddlg.try_get("diceList") if isinstance(ddlg, OwnedRef) else None
            ditems = (
                dlist_ref.as_list(16)
                if isinstance(dlist_ref, OwnedRef) and "List" in dlist_ref.class_name()
                else (dlist_ref.as_array(16) if isinstance(dlist_ref, OwnedRef) else [])
            )
            for raw_i, dit in enumerate(ditems):
                lbl = ""
                if isinstance(dit, OwnedRef):
                    en = dit.try_any("isEnable", "enable", default=True)
                    if en is False:
                        continue
                    num_v = dit.try_any("num", "number", "diceNum", "value", default=None)
                    txt = dit.try_any("text", "label", "message", "title", "m_text", default="")
                    lbl = self._read_tmp_text(txt)
                    if not lbl and isinstance(num_v, int) and num_v > 0:
                        lbl = tr("prompt.dice", num_v=num_v)
                elif isinstance(dit, int) and dit > 0:
                    lbl = tr("prompt.dice", num_v=dit)
                elif isinstance(dit, str):
                    lbl = self._read_tmp_text(dit)
                if not lbl:
                    lbl = tr("prompt.dice_option", number=raw_i + 1)
                opts.append(
                    PromptOption(index=len(opts), action_type="dialog", label=lbl, meta={"raw_idx": raw_i, "dlg": "dice"})
                )
            if not opts:
                for di in range(6):
                    opts.append(
                        PromptOption(index=di, action_type="dialog", label=tr("prompt.dice_option", number=di + 1), meta={"raw_idx": di, "dlg": "dice"})
                    )
        elif showing_dlg_name == "pullDownDialog" or dt_name in ("SelType", "SelAttr", "SelNum"):
            dialog_kind = "pulldown"
            pdd = showing_dlg_obj if showing_dlg_name == "pullDownDialog" else w.try_get("pullDownDialog")
            p_sel_num = pdd.try_any("selectNum", "m_SelectNum", "maxSelectNum", default=0) if isinstance(pdd, OwnedRef) else 0
            if isinstance(p_sel_num, int) and p_sel_num > 0:
                dlg_max_select = p_sel_num
            elif isinstance(sel_num, int) and sel_num > 0:
                dlg_max_select = sel_num
            slist = pdd.try_get("selectionList") if isinstance(pdd, OwnedRef) else None
            pitems = (
                slist.as_list(40)
                if isinstance(slist, OwnedRef) and "List" in slist.class_name()
                else (slist.as_array(40) if isinstance(slist, OwnedRef) else [])
            )
            for raw_i, pit in enumerate(pitems):
                lbl = ""
                if isinstance(pit, str):
                    lbl = self._read_tmp_text(pit)
                elif isinstance(pit, int):
                    lbl = str(pit)
                elif isinstance(pit, OwnedRef):
                    en = pit.try_any("isEnable", "enable", default=True)
                    if en is False:
                        continue
                    txt = pit.try_any(
                        "text", "title", "message", "label", "m_text", "name", "str", "textItem", "labelText", "value",
                        default="",
                    )
                    if isinstance(txt, int):
                        lbl = str(txt)
                    else:
                        lbl = self._read_tmp_text(txt)
                opts.append(
                    PromptOption(
                        index=len(opts),
                        action_type="dialog",
                        label=lbl or tr("prompt.option", number=raw_i + 1),
                        meta={"raw_idx": raw_i, "dlg": "pulldown"},
                        match_text=lbl or f"#{raw_i + 1}",
                    )
                )
            if not opts and sel_strs:
                for raw_i, s in enumerate(sel_strs):
                    en = sel_ens[raw_i] if raw_i < len(sel_ens) else True
                    if en is False:
                        continue
                    lbl = self._read_tmp_text(s)
                    opts.append(
                        PromptOption(
                            index=len(opts),
                            action_type="dialog",
                            label=lbl or tr("prompt.option", number=raw_i + 1),
                            meta={"raw_idx": raw_i, "dlg": "pulldown"},
                            match_text=lbl or f"#{raw_i + 1}",
                        )
                    )
        elif dt_name in ("YesNo", "Confirm", "Ok", "Info"):
            dialog_kind = "info" if dt_name == "Info" else ("ok" if dt_name == "Ok" else "confirm")
            opts.append(PromptOption(index=0, action_type="dialog", label=ui_right or (tr("prompt.confirm") if dt_name in ("Ok", "Info") else tr("prompt.yes"))))
            if dt_name not in ("Ok", "Info"):
                opts.append(PromptOption(index=1, action_type="dialog", label=ui_left or tr("prompt.no")))
        elif dt_name == "SelStand":
            dialog_kind = "selstand"
            # Decode posMaskSummon bitmask (YGO standard: 0x1=表攻, 0x4=表守, 0x8=里守; compact fallback: 0x2=表守)
            stand_choices: List[Tuple[str, int]] = []
            if pos_mask_summon > 0:
                if pos_mask_summon & 0x1:
                    stand_choices.append((tr("prompt.faceup_attack"), 0x1))
                if pos_mask_summon & 0x4:
                    stand_choices.append((tr("prompt.faceup_defense"), 0x4))
                elif (pos_mask_summon & 0x2) and not (pos_mask_summon & 0xC):
                    stand_choices.append((tr("prompt.faceup_defense"), 0x2))
                if pos_mask_summon & 0x8:
                    stand_choices.append((tr("prompt.facedown_defense"), 0x8))
            if not stand_choices:
                stand_choices = [(tr("prompt.faceup_attack"), 0x1), (tr("prompt.faceup_defense"), 0x4)]
            for idx_s, (slbl, smask) in enumerate(stand_choices):
                opts.append(
                    PromptOption(
                        index=idx_s,
                        action_type="position",
                        label=slbl,
                        meta={"pos_bit": smask, "dlg": "selstand"},
                    )
                )
        elif ui_select_items:
            dialog_kind = "select"
            for raw_i, lbl, en_b in ui_select_items:
                if not en_b:
                    continue
                opts.append(
                    PromptOption(index=len(opts), action_type="dialog", label=lbl, meta={"raw_idx": raw_i, "dlg": "select"})
                )
        else:
            count = sel_num if isinstance(sel_num, int) and sel_num > 0 else len(sel_strs)
            for i in range(min(count, max(len(sel_strs), count))):
                s = sel_strs[i] if i < len(sel_strs) else ""
                en = sel_ens[i] if i < len(sel_ens) else True
                if en is False:
                    continue
                lbl = s if isinstance(s, str) and s.strip() else tr("prompt.option", number=i + 1)
                opts.append(PromptOption(index=len(opts), action_type="dialog", label=lbl, meta={"raw_idx": i}))

        if dt_name == "Sort":
            if not dialog_kind:
                dialog_kind = "sort"
            dlg_hints.append(tr("prompt.sort_hint"))

        # Also include activatable cards if this dialog happens during CheckTiming/CheckChain
        if act in (4, 5, 6):
            for c in all_cards.values():
                act_cmds = [cmd for cmd in c.commands if cmd in ACTIONABLE_CMD_BITS]
                if act_cmds:
                    zlabel = pos_short_label(c.pos_id, is_mine=(c.controller == 0))
                    cname = self.db.name_by_cid(c.cid) if c.cid > 0 else tr("prompt.card")
                    for cmd in act_cmds:
                        opts.append(
                            PromptOption(
                                index=len(opts),
                                action_type=cmd.lower(),
                                label=f"{CMD_BIT_LABELS.get(cmd, cmd)} {zlabel}:{cname}",
                                cid=c.cid,
                                uid=c.uid,
                                pos_id=c.pos_id,
                                slot_index=c.index,
                                meta={"cmd_bit": cmd, "is_mine": (c.controller == 0)},
                            )
                        )

        kind = (
            "CHECK_CHAIN"
            if act == 5
            else ("CHECK_TIMING" if act == 4 else ("SUMMON_CHANCE" if act == 6 else "DIALOG"))
        )
        summary = ui_msg or f"{DLG_TYPE_LABELS.get(dt_name, dt_name)}"
        if act in (4, 5, 6):
            summary = f"[{MENU_ACT_LABELS.get(act_name, act_name)}] {summary}"

        sig = (
            f"DLG:{snap.turn}:{snap.phase}:bs{snap.battle_step}ds{snap.damage_step}:"
            f"{act}:{dt_name}:{showing_dlg_name}:{text_id}:{sel_num}:{yesno}:{pos_mask_summon}"
        )
        return PendingPrompt(
            signature=sig,
            kind=kind,
            act_type=act,
            act_type_name=act_name,
            summary=summary,
            hint=tr("common.hint_separator").join(dlg_hints),
            dialog_type=dt_name,
            min_select=dlg_min_select,
            max_select=dlg_max_select,
            cancelable=(dt_name not in ("Ok", "Info")),
            options=opts,
            raw_data={
                "text_id": text_id,
                "sel_num": sel_num,
                "yesno": yesno,
                "pos_mask_summon": pos_mask_summon,
                "ui_msg": ui_msg,
                "dialog_kind": dialog_kind,
            },
        )

    def _build_command_prompt(
        self,
        snap: DuelSnapshot,
        act: int,
        act_name: str,
        my_team: int,
        all_cards: Dict[int, CardSnapshot],
        pos_cells: Dict[Tuple[int, int], Dict[str, Any]],
    ) -> Optional[PendingPrompt]:
        opts: List[PromptOption] = []

        # Order: Hand -> My Field -> Extra -> Grave -> Removed -> Other
        def _sort_key(c: CardSnapshot) -> Tuple[int, int, int]:
            if c.controller == 0 and c.pos_id == POS_HAND:
                grp = 0
            elif c.controller == 0 and POS_MZONE_START <= c.pos_id <= POS_FIELD:
                grp = 1
            elif c.controller == 0 and c.pos_id == POS_EXTRA:
                grp = 2
            elif c.controller == 0 and c.pos_id == POS_GRAVE:
                grp = 3
            elif c.controller == 0 and c.pos_id == POS_EXCLUDE:
                grp = 4
            else:
                grp = 5
            return (grp, c.pos_id, c.index)

        seen_deck_draw = False
        for c in sorted(all_cards.values(), key=_sort_key):
            act_cmds = [cmd for cmd in c.commands if cmd in ACTIONABLE_CMD_BITS]
            if not act_cmds:
                continue
            zlabel = pos_short_label(c.pos_id, is_mine=(c.controller == 0))
            if c.pos_id == POS_HAND:
                zlabel = tr("prompt.hand_slot", index=c.index)
            cname = self.db.name_by_cid(c.cid) if c.cid > 0 else tr("prompt.set_card")
            for cmd in act_cmds:
                if cmd == "Draw" and c.pos_id == POS_DECK:
                    if seen_deck_draw:
                        continue
                    seen_deck_draw = True
                    opts.append(
                        PromptOption(
                            index=len(opts),
                            action_type="draw",
                            label=tr("prompt.draw_card"),
                            pos_id=POS_DECK,
                            meta={"cmd_bit": cmd, "is_mine": True},
                        )
                    )
                    continue
                cn = CMD_BIT_LABELS.get(cmd, cmd)
                opts.append(
                    PromptOption(
                        index=len(opts),
                        action_type=cmd.lower(),
                        label=f"{cn} {zlabel}:{cname}",
                        cid=c.cid,
                        uid=c.uid,
                        pos_id=c.pos_id,
                        slot_index=c.index,
                        meta={"cmd_bit": cmd, "text_id": c.command_text_id, "is_mine": (c.controller == 0)},
                    )
                )

        # Zone-level commands not already represented by a card uid (e.g. Extra Deck SpSummon zone button)
        seen_zone_cmds = {(o.pos_id, o.meta.get("cmd_bit")) for o in opts}
        for pos_id in (POS_EXTRA, POS_GRAVE, POS_EXCLUDE, POS_DECK):
            cell = pos_cells.get((my_team, pos_id))
            if not cell:
                continue
            for cmd in decode_cmd_bits(cell["nComBit"]):
                if cmd not in ACTIONABLE_CMD_BITS:
                    continue
                if (pos_id, cmd) in seen_zone_cmds:
                    continue
                zlabel = pos_short_label(pos_id, is_mine=True)
                opts.append(
                    PromptOption(
                        index=len(opts),
                        action_type=cmd.lower(),
                        label=tr("prompt.command_zone", cmd=CMD_BIT_LABELS.get(cmd, cmd), zlabel=zlabel),
                        pos_id=pos_id,
                        meta={"cmd_bit": cmd, "zone_level": True},
                    )
                )

        # Movable phases (Main1 -> Battle / End, Battle -> Main2 / End, Main2 -> End)
        if act in (2, 3):
            for p_id in snap.movable_phases:
                if p_id == snap.phase:
                    continue
                opts.append(
                    PromptOption(
                        index=len(opts),
                        action_type="phase",
                        label=tr("prompt.change_phase", p_id=MD_PHASE_LABELS.get(p_id, str(p_id))),
                        meta={"target_phase": p_id},
                    )
                )

        # In timing/chain/summon-chance windows, explicitly include pass/cancel option
        if act in (4, 5, 6):
            opts.append(
                PromptOption(
                    index=len(opts),
                    action_type="pass",
                    label=tr("prompt.pass"),
                )
            )

        if not opts and act not in (4, 5, 6):
            return None

        kind_map = {
            1: "DRAW_PHASE",
            2: "IDLE",
            3: "BATTLE",
            4: "CHECK_TIMING",
            5: "CHECK_CHAIN",
            6: "SUMMON_CHANCE",
        }
        kind = kind_map.get(act, "IDLE")
        summary = MENU_ACT_LABELS.get(act_name, act_name)
        if act in (4, 5, 6):
            summary = f"⚡ {summary}!"

        sig_parts = [f"{kind}:{snap.turn}:{snap.phase}:bs{snap.battle_step}ds{snap.damage_step}:{len(opts)}"]
        for o in opts[:20]:
            sig_parts.append(f"{o.action_type}:{o.uid}:{o.pos_id}:{o.cid}")
        sig = hashlib.md5("|".join(sig_parts).encode()).hexdigest()[:16]
        return PendingPrompt(
            signature=sig,
            kind=kind,
            act_type=act,
            act_type_name=act_name,
            summary=summary,
            cancelable=(act in (4, 5, 6)),
            options=opts,
        )
