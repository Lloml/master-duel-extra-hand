"""Data models for Yu-Gi-Oh! Master Duel read-only duel state & timing prompts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class CardSnapshot:
    uid: int = 0
    cid: int = 0  # Konami Master Duel card ID (0 = hidden / face-down opponent card)
    owner: int = 0
    controller: int = 0  # 0 = me, 1 = opponent (relative to local player)
    pos_id: int = -1  # MD position 0..17
    index: int = 0
    face_up: bool = True
    is_attack: bool = True  # Monster battle position (True=ATK, False=DEF)
    is_turn: bool = False  # Defense/sideways flag from engine
    atk: int = 0
    defense: int = 0
    org_atk: int = 0
    org_def: int = 0
    level: int = 0
    rank: int = 0
    link_num: int = 0
    disabled: bool = False
    attack_ready: bool = False
    is_public: bool = False
    overlay_count: int = 0
    overlay_cids: List[int] = field(default_factory=list)
    commands: List[str] = field(default_factory=list)
    command_mask: int = 0
    command_text_id: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "uid": self.uid,
            "cid": self.cid,
            "owner": self.owner,
            "controller": self.controller,
            "pos_id": self.pos_id,
            "index": self.index,
            "face_up": self.face_up,
            "is_attack": self.is_attack,
            "atk": self.atk,
            "defense": self.defense,
            "org_atk": self.org_atk,
            "org_def": self.org_def,
            "level": self.level,
            "rank": self.rank,
            "link_num": self.link_num,
            "disabled": self.disabled,
            "attack_ready": self.attack_ready,
            "is_public": self.is_public,
            "overlay_count": self.overlay_count,
            "overlay_cids": self.overlay_cids,
            "commands": self.commands,
        }


@dataclass
class PromptOption:
    index: int
    action_type: str  # e.g. action, summon, summon_sp, set, set_monst, attack, place, target, select, phase, dialog
    label: str
    cid: int = 0
    uid: int = 0
    pos_id: int = -1
    slot_index: int = -1
    meta: Dict[str, Any] = field(default_factory=dict)
    match_text: str = ""  # what to look for on the game's own buttons when it differs from the label

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "action_type": self.action_type,
            "label": self.label,
            "cid": self.cid,
            "uid": self.uid,
            "pos_id": self.pos_id,
            "slot_index": self.slot_index,
            "meta": self.meta,
        }


@dataclass
class PendingPrompt:
    signature: str
    kind: str  # IDLE, BATTLE, CHECK_TIMING, CHECK_CHAIN, SUMMON_CHANCE, SELECT_PLACE, SELECT_TARGET, SELECT_LIST, DIALOG
    act_type: int
    act_type_name: str
    summary: str
    hint: str = ""
    dialog_type: str = ""
    list_type: str = ""
    min_select: int = 1
    max_select: int = 1
    cancelable: bool = False
    trigger_cid: int = 0
    options: List[PromptOption] = field(default_factory=list)
    raw_data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "kind": self.kind,
            "act_type": self.act_type,
            "act_type_name": self.act_type_name,
            "summary": self.summary,
            "hint": self.hint,
            "dialog_type": self.dialog_type,
            "list_type": self.list_type,
            "min_select": self.min_select,
            "max_select": self.max_select,
            "cancelable": self.cancelable,
            "trigger_cid": self.trigger_cid,
            "options": [o.to_dict() for o in self.options],
        }


@dataclass
class PlayerBoard:
    # 0..4 Main Monster Zones, 5..6 Extra Monster Zones (stored on controller's board)
    mzone: Dict[int, CardSnapshot] = field(default_factory=dict)
    # 7..11 S/T Zones, 12 Field Zone
    szone: Dict[int, CardSnapshot] = field(default_factory=dict)
    hand: List[CardSnapshot] = field(default_factory=list)
    grave: List[CardSnapshot] = field(default_factory=list)
    removed: List[CardSnapshot] = field(default_factory=list)
    extra: List[CardSnapshot] = field(default_factory=list)
    deck_count: int = 0
    extra_count: int = 0
    hand_count: int = 0
    grave_count: int = 0
    removed_count: int = 0
    do_put_monst: int = 0
    do_summon: bool = False
    do_sp_summon: bool = False


@dataclass
class DuelSnapshot:
    connected: bool = False
    pid: Optional[int] = None
    in_duel: bool = False
    view_stack: List[str] = field(default_factory=list)
    work_mode: str = ""  # "pvpWork" | "threadWork"
    is_online: bool = False
    game_mode: int = 0
    my_team: int = 0
    duel_key: str = ""  # Changes whenever a new duel begins

    turn: int = 0
    turn_player: int = 0  # 0 = me, 1 = opponent (relative!)
    phase: int = 6
    phase_name: str = "Null"
    battle_step: int = 0
    damage_step: int = 0
    movable_phases: List[int] = field(default_factory=list)

    lp: List[int] = field(default_factory=lambda: [8000, 8000])  # [me, opp]
    time_left: int = 0
    time_total: int = 0
    timer_active: bool = False
    timer_is_input: bool = False
    activate_confirm_mode: str = "Auto"
    activate_toggle_mode: str = ""

    boards: List[PlayerBoard] = field(default_factory=lambda: [PlayerBoard(), PlayerBoard()])
    chain_stack: List[Dict[str, Any]] = field(default_factory=list)

    inputting: bool = False
    input_available: bool = False
    current_act_type: int = 0
    current_act_type_name: str = "Null"
    needs_action: bool = False
    prompt: Optional[PendingPrompt] = None

    log_size: int = 0
    recent_events: List[str] = field(default_factory=list)
    duel_start: bool = False
    duel_over: bool = False
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "connected": self.connected,
            "pid": self.pid,
            "in_duel": self.in_duel,
            "view_stack": self.view_stack,
            "work_mode": self.work_mode,
            "is_online": self.is_online,
            "my_team": self.my_team,
            "duel_key": self.duel_key,
            "turn": self.turn,
            "turn_player": self.turn_player,
            "phase": self.phase,
            "phase_name": self.phase_name,
            "battle_step": self.battle_step,
            "damage_step": self.damage_step,
            "movable_phases": self.movable_phases,
            "lp": self.lp,
            "time_left": self.time_left,
            "time_total": self.time_total,
            "activate_confirm_mode": self.activate_confirm_mode,
            "inputting": self.inputting,
            "input_available": self.input_available,
            "current_act_type": self.current_act_type,
            "current_act_type_name": self.current_act_type_name,
            "needs_action": self.needs_action,
            "prompt": self.prompt.to_dict() if self.prompt else None,
            "chain_stack": self.chain_stack,
            "log_size": self.log_size,
            "recent_events": self.recent_events,
            "duel_over": self.duel_over,
            "error": self.error,
            "my_board": {
                "mzone": {str(k): v.to_dict() for k, v in self.boards[0].mzone.items()},
                "szone": {str(k): v.to_dict() for k, v in self.boards[0].szone.items()},
                "hand": [c.to_dict() for c in self.boards[0].hand],
                "grave": [c.to_dict() for c in self.boards[0].grave],
                "removed": [c.to_dict() for c in self.boards[0].removed],
                "extra": [c.to_dict() for c in self.boards[0].extra],
                "counts": {
                    "deck": self.boards[0].deck_count,
                    "hand": self.boards[0].hand_count,
                    "extra": self.boards[0].extra_count,
                    "grave": self.boards[0].grave_count,
                    "removed": self.boards[0].removed_count,
                },
            },
            "opp_board": {
                "mzone": {str(k): v.to_dict() for k, v in self.boards[1].mzone.items()},
                "szone": {str(k): v.to_dict() for k, v in self.boards[1].szone.items()},
                "hand": [c.to_dict() for c in self.boards[1].hand],
                "grave": [c.to_dict() for c in self.boards[1].grave],
                "removed": [c.to_dict() for c in self.boards[1].removed],
                "extra_public": [c.to_dict() for c in self.boards[1].extra if c.face_up or c.is_public],
                "counts": {
                    "deck": self.boards[1].deck_count,
                    "hand": self.boards[1].hand_count,
                    "extra": self.boards[1].extra_count,
                    "grave": self.boards[1].grave_count,
                    "removed": self.boards[1].removed_count,
                },
            },
        }
