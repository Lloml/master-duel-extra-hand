"""Ultra-compact Chinese board formatter with per-duel seen_cards dedup cache.

Adapted from ygo_protocol/ygopro/compact_view.py for Master Duel DuelSnapshot.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Dict, List, Optional, Set, Tuple

from .carddb import CardDB, CardInfo
from .constants import (
    MD_PHASE_SHORT,
    POS_EMZ_LEFT,
    POS_EMZ_RIGHT,
    POS_FIELD,
    POS_MZONE_START,
    POS_SZONE_END,
    POS_SZONE_START,
    TYPE_CONTINUOUS,
    TYPE_COUNTER,
    TYPE_EQUIP,
    TYPE_FIELD,
    TYPE_FUSION,
    TYPE_LINK,
    TYPE_MONSTER,
    TYPE_NORMAL,
    TYPE_PENDULUM,
    TYPE_QUICKPLAY,
    TYPE_SPELL,
    TYPE_SYNCHRO,
    TYPE_TRAP,
    TYPE_TUNER,
    TYPE_XYZ,
)
from .state import CardSnapshot, DuelSnapshot, PendingPrompt

_BOILERPLATE_RULES: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"这个卡名的[①②③④]+的效果1回合各能使用1次[。，]?\s*"), "[各1/T]"),
    (re.compile(r"这个卡名的[①②③④]+的效果1回合只能有1次使用其中任意1个[。，]?\s*"), "[任选1/T]"),
    (re.compile(r"这个卡名的效果1回合只能使用1次[。，]?\s*"), "[1/T]"),
    (re.compile(r"这个卡名的作为①的方法的特殊召唤1回合只能有1次[。，]?\s*"), "[特召1/T]"),
    (re.compile(r"自己的主要阶段才能发动。"), "主阶发动:"),
    (re.compile(r"魔法与陷阱区域"), "魔陷区"),
    (re.compile(r"怪兽区域"), "怪兽区"),
    (re.compile(r"额外卡组"), "额外"),
    (re.compile(r"特殊召唤"), "特召"),
    (re.compile(r"通常召唤"), "通召"),
    (re.compile(r"表侧表示"), "表侧"),
    (re.compile(r"里侧守备表示"), "里守"),
    (re.compile(r"表侧攻击表示"), "表攻"),
    (re.compile(r"表侧守备表示"), "表守"),
    (re.compile(r"加入手卡"), "检索"),
    (re.compile(r"送去墓地"), "送墓"),
    (re.compile(r"回到手卡"), "回手"),
    (re.compile(r"才能发动。"), "发:"),
    (re.compile(r"的场合才能发动。"), "时发:"),
    (re.compile(r"的场合发动。"), "时必发:"),
]


def summarize_card_desc(info: CardInfo, max_len: int = 118) -> str:
    if info.type & TYPE_NORMAL and info.type & TYPE_MONSTER:
        return "通常怪兽(无效果)"
    text = " ".join(info.desc.split())
    if not text:
        return ""
    for pat, repl in _BOILERPLATE_RULES:
        text = pat.sub(repl, text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def short_card_type(info: CardInfo) -> str:
    if info.type & TYPE_MONSTER:
        tags = []
        if info.type & TYPE_LINK:
            arrows = info.link_arrows_str
            tags.append(f"L{info.real_level}[{arrows}]" if arrows else f"L{info.real_level}")
        elif info.type & TYPE_XYZ:
            tags.append(f"R{info.real_level}")
        else:
            tags.append(f"★{info.real_level}")
        if info.type & TYPE_TUNER:
            tags.append("调")
        if info.type & TYPE_SYNCHRO:
            tags.append("同调")
        elif info.type & TYPE_FUSION:
            tags.append("融合")
        elif info.type & TYPE_NORMAL:
            tags.append("通")
        atk_s = "?" if info.atk < 0 else str(info.atk)
        if info.type & TYPE_LINK:
            return f"{''.join(tags)} {atk_s}"
        p_s = ""
        if info.type & TYPE_PENDULUM:
            p_s = f" P{info.lscale}" if info.lscale == info.rscale else f" P{info.lscale}/{info.rscale}"
        def_s = "?" if info.defense < 0 else str(info.defense)
        return f"{''.join(tags)}{p_s} {atk_s}/{def_s}"
    if info.type & TYPE_SPELL:
        if info.type & TYPE_QUICKPLAY:
            return "速攻魔"
        if info.type & TYPE_FIELD:
            return "场地魔"
        if info.type & TYPE_CONTINUOUS:
            return "永续魔"
        if info.type & TYPE_EQUIP:
            return "装备魔"
        return "魔法"
    if info.type & TYPE_TRAP:
        if info.type & TYPE_COUNTER:
            return "反击陷"
        if info.type & TYPE_CONTINUOUS:
            return "永续陷"
        return "陷阱"
    return "卡"


def _fmt_mzone_slot(pos_id: int) -> str:
    if pos_id == POS_EMZ_LEFT:
        return "EMZ左"
    if pos_id == POS_EMZ_RIGHT:
        return "EMZ右"
    return f"M{pos_id}"


def _fmt_szone_slot(pos_id: int) -> str:
    if pos_id == POS_FIELD:
        return "场"
    return f"S{pos_id - POS_SZONE_START}"


def _fmt_field_card(c: CardSnapshot, db: CardDB) -> str:
    is_m = POS_MZONE_START <= c.pos_id <= POS_EMZ_RIGHT
    if c.cid <= 0:
        if is_m:
            return "里(守)" if not c.is_attack else "里"
        return "里(盖)"
    info = db.get_by_cid(c.cid)
    name = info.name if info else f"#{c.cid}"
    if is_m:
        if not c.face_up:
            return f"{name}(里守)"
        pos_s = "攻" if c.is_attack else "守"
        atk = c.atk if (c.atk or c.org_atk or not info) else info.atk
        defn = c.defense if (c.defense or c.org_def or not info) else info.defense
        if (info and (info.type & TYPE_LINK)) or c.link_num > 0:
            arrows = info.link_arrows_str if info else ""
            arr_s = f"[{arrows}]" if arrows else ""
            stat = f"{atk}{pos_s}{arr_s}"
        else:
            stat = f"{atk}/{defn}{pos_s}"
        ov_cnt = max(c.overlay_count, len(c.overlay_cids))
        if c.overlay_cids:
            mat_names = [db.name_by_cid(mcid) for mcid in c.overlay_cids]
            mat_str = ",".join(mat_names)
            if len(mat_str) > 28:
                shown: List[str] = []
                cur_len = 0
                for mn in mat_names:
                    if shown and cur_len + len(mn) + 1 > 26:
                        shown.append(f"+{len(mat_names) - len(shown)}")
                        break
                    shown.append(mn)
                    cur_len += len(mn) + (1 if len(shown) > 1 else 0)
                mat_str = ",".join(shown)
                if len(mat_str) > 30:
                    mat_str = mat_str[:29] + "…"
            ov = f"素x{ov_cnt}[{mat_str}]"
        elif ov_cnt > 0:
            ov = f"素x{ov_cnt}"
        else:
            ov = ""
        dis = "[无效]" if c.disabled else ""
        return f"{name}({stat}{ov}){dis}"
    # Spell / Trap / Field
    if not c.face_up:
        return f"{name}(盖)"
    dis = "[无效]" if c.disabled else ""
    if c.pos_id in (POS_SZONE_START, POS_SZONE_END) and info and (info.type & TYPE_PENDULUM):
        p_s = f"P{info.lscale}" if info.lscale == info.rscale else f"P{info.lscale}/{info.rscale}"
        return f"{name}(表{p_s}){dis}"
    return f"{name}(表){dis}"


def _fmt_hand_card(c: CardSnapshot, db: CardDB) -> str:
    if c.cid <= 0:
        return "未知"
    info = db.get_by_cid(c.cid)
    pub = "[公开]" if c.is_public else ""
    if not info:
        return f"#{c.cid}{pub}"
    return f"{info.name}({short_card_type(info)}){pub}"


def _fmt_pile(cards: List[CardSnapshot], db: CardDB, max_unique: int = 10) -> str:
    if not cards:
        return ""
    ordered_names: List[str] = []
    counts: Counter[str] = Counter()
    for c in reversed(cards):
        name = db.name_by_cid(c.cid) if c.cid > 0 else "里"
        if name not in counts:
            ordered_names.append(name)
        counts[name] += 1
    parts = [f"{n}x{counts[n]}" if counts[n] > 1 else n for n in ordered_names[:max_unique]]
    if len(ordered_names) > max_unique:
        parts.append(f"+{len(ordered_names) - max_unique}种")
    return ", ".join(parts)


class CompactViewManager:
    """Per-duel seen_cards cache + ultra-compact Chinese duel view renderer."""

    def __init__(self, max_desc_len: int = 115) -> None:
        self.max_desc_len = max_desc_len
        self._duel_key: str = ""
        self.seen_cids: Set[int] = set()

    def reset(self) -> None:
        self.seen_cids.clear()

    def _sync_duel(self, snap: DuelSnapshot) -> None:
        if snap.duel_key and snap.duel_key != self._duel_key:
            self._duel_key = snap.duel_key
            self.seen_cids.clear()

    def _collect_visible_cids(
        self, snap: DuelSnapshot, include_extra: bool = False
    ) -> List[int]:
        cids: List[int] = []
        seen_local: Set[int] = set()

        def add(cid: int) -> None:
            if cid > 0 and cid not in seen_local:
                seen_local.add(cid)
                cids.append(cid)

        b0, b1 = snap.boards[0], snap.boards[1]
        for c in b0.hand:
            add(c.cid)
        for c in b1.hand:
            if c.cid > 0 and c.is_public:
                add(c.cid)
        for b in (b0, b1):
            for c in b.mzone.values():
                add(c.cid)
                for mcid in c.overlay_cids:
                    add(mcid)
            for c in b.szone.values():
                add(c.cid)
        if snap.prompt:
            add(snap.prompt.trigger_cid)
            for o in snap.prompt.options:
                add(o.cid)
        for ch in snap.chain_stack:
            add(int(ch.get("cid", 0)))
        for b in (b0, b1):
            for c in b.grave[-6:]:
                add(c.cid)
            for c in b.removed[-4:]:
                add(c.cid)
        if include_extra:
            for c in b0.extra:
                add(c.cid)
        return cids

    def render(
        self,
        snap: DuelSnapshot,
        db: CardDB,
        include_extra: bool = False,
        commit_seen: bool = True,
    ) -> Tuple[str, Dict[int, str]]:
        if not snap.connected:
            return f"[MD未连接] {snap.error or '未检测到 masterduel.exe'}", {}
        if not snap.in_duel:
            views = " -> ".join(v.split(".")[-1] for v in snap.view_stack[-4:]) or "未知界面"
            return f"[MD在线 PID={snap.pid}] 当前不在决斗中 (界面: {views})", {}

        self._sync_duel(snap)
        b0, b1 = snap.boards[0], snap.boards[1]

        turn_who = "我" if snap.turn_player == 0 else "敌"
        phase_s = MD_PHASE_SHORT.get(snap.phase, snap.phase_name)
        step_s = ""
        if snap.phase == 3:
            if snap.damage_step > 0:
                step_s = f" 伤阶{snap.damage_step}"
            elif snap.battle_step > 0:
                step_s = f" 战步{snap.battle_step}"
        mode_s = "联机" if snap.is_online else "Solo"
        time_s = f" | 时:{snap.time_left}s" if snap.time_left > 0 else ""
        tog = snap.activate_toggle_mode or snap.activate_confirm_mode
        tog_s = f" | 连锁:{tog}" if tog else ""
        summon_s = " [已通召]" if (snap.turn_player == 0 and b0.do_put_monst == 0) else ""

        lines: List[str] = [
            f"T{snap.turn}({turn_who}) {phase_s}{step_s} [{mode_s}]{summon_s} | "
            f"LP 我:{snap.lp[0]} 敌:{snap.lp[1]}{time_s}{tog_s} | "
            f"牌库 我{b0.deck_count}/手{b0.hand_count}/额{b0.extra_count} "
            f"敌{b1.deck_count}/手{b1.hand_count}/额{b1.extra_count}"
        ]

        if snap.duel_over:
            lines.append("🏁 决斗已结束")

        # Opponent board
        opp_m = [
            f"{_fmt_mzone_slot(pid)}:{_fmt_field_card(b1.mzone[pid], db)}"
            for pid in sorted(b1.mzone)
        ]
        opp_s = [
            f"{_fmt_szone_slot(pid)}:{_fmt_field_card(b1.szone[pid], db)}"
            for pid in sorted(b1.szone)
        ]
        opp_pub_hand = [c for c in b1.hand if c.cid > 0 and c.is_public]
        opp_pub_extra = [c for c in b1.extra if c.cid > 0 and (c.face_up or c.is_public)]
        opp_parts = []
        if opp_m:
            opp_parts.append("怪:" + " ".join(opp_m))
        if opp_s:
            opp_parts.append("魔陷:" + " ".join(opp_s))
        if opp_pub_hand:
            opp_parts.append("公开手:" + ",".join(db.name_by_cid(c.cid) for c in opp_pub_hand))
        if opp_pub_extra:
            opp_parts.append("表额:" + ",".join(db.name_by_cid(c.cid) for c in opp_pub_extra[:6]))
        if b1.grave:
            opp_parts.append(f"墓({b1.grave_count}):{_fmt_pile(b1.grave, db, 6)}")
        if b1.removed:
            opp_parts.append(f"除({b1.removed_count}):{_fmt_pile(b1.removed, db, 4)}")
        lines.append("敌场 | " + (" | ".join(opp_parts) if opp_parts else "空"))

        # Self board
        my_m = [
            f"{_fmt_mzone_slot(pid)}:{_fmt_field_card(b0.mzone[pid], db)}"
            for pid in sorted(b0.mzone)
        ]
        my_s = [
            f"{_fmt_szone_slot(pid)}:{_fmt_field_card(b0.szone[pid], db)}"
            for pid in sorted(b0.szone)
        ]
        my_parts = []
        if my_m:
            my_parts.append("怪:" + " ".join(my_m))
        if my_s:
            my_parts.append("魔陷:" + " ".join(my_s))
        if b0.grave:
            my_parts.append(f"墓({b0.grave_count}):{_fmt_pile(b0.grave, db, 8)}")
        if b0.removed:
            my_parts.append(f"除({b0.removed_count}):{_fmt_pile(b0.removed, db, 4)}")
        lines.append("我场 | " + (" | ".join(my_parts) if my_parts else "空"))

        # Self hand
        if b0.hand:
            hand_items = [f"[{i}]{_fmt_hand_card(c, db)}" for i, c in enumerate(b0.hand)]
            lines.append(f"我手({len(b0.hand)}): " + " ".join(hand_items))
        else:
            lines.append("我手(0): 空")

        # Self Extra Deck (on request or first appearance)
        if include_extra and b0.extra:
            lines.append(f"我额({len(b0.extra)}): {_fmt_pile(b0.extra, db, 15)}")

        # Active chain stack
        if snap.chain_stack:
            chain_items = [
                f"C{c['ct']}:{'我' if c['controller'] == 0 else '敌'}{c['name']}"
                for c in snap.chain_stack
            ]
            lines.append("当前连锁: " + " -> ".join(chain_items))

        # Deduplicated new card summaries (first appearance only)
        visible_cids = self._collect_visible_cids(snap, include_extra=include_extra)
        new_notes: Dict[int, str] = {}
        for cid in visible_cids:
            if cid in self.seen_cids:
                continue
            info = db.get_by_cid(cid)
            if info is None:
                continue
            desc = summarize_card_desc(info, self.max_desc_len)
            if desc:
                new_notes[cid] = f"{info.name}[{short_card_type(info)}]: {desc}"

        if commit_seen and new_notes:
            self.seen_cids.update(new_notes.keys())

        if new_notes:
            lines.append("新卡速览(仅首见):")
            for note in new_notes.values():
                lines.append(f"  * {note}")

        if snap.recent_events:
            lines.append("近况: " + " ; ".join(snap.recent_events))

        # Active prompt / timing / legal actions
        pr: Optional[PendingPrompt] = snap.prompt
        if pr is not None:
            hdr = f"待决 [{pr.kind}] {pr.summary}"
            if pr.hint:
                hdr += f" | 提示:{pr.hint}"
            if pr.raw_data.get("is_card_declare") and "search_text" not in (pr.hint or ""):
                hdr += ' | 提示:可通过 md_act(search_text="卡名") 搜索并宣言'
            if pr.kind == "SELECT_LIST":
                hdr += f" | 选{pr.min_select}~{pr.max_select}张" + ("(可取消)" if pr.cancelable else "")
            lines.append(hdr)
            for opt in pr.options:
                lines.append(f"  {opt.index}:[{opt.action_type}] {opt.label}")
        elif not snap.duel_over:
            lines.append(
                f"状态: 等待中 (act={snap.current_act_type_name}, inputting={snap.inputting}, avail={snap.input_available})"
            )

        return "\n".join(lines), new_notes
