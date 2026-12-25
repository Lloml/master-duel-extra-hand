"""Constants and enums for Yu-Gi-Oh! Master Duel IL2CPP Engine & YGOPro CardDB."""

from __future__ import annotations

from typing import Dict, List

from .i18n import tr

# Verified GameAssembly.dll SHA-256 -> il2cpp class table RVA
SUPPORTED_LAYOUTS: Dict[str, int] = {
    "ca24a284a86dc394f6b0cbeaad455d29e5f6b95fc8db8fc42812b29de3c7620c": 63406416,
    "9248d99205f6a35a53b53076d53e06fa4c353e07052fd41277cab18f370740f6": 66100576,
}

# YgomGame.Duel.Engine.MenuActType
MENU_ACT_TYPES: List[str] = [
    "Null",
    "DrawPhase",
    "MainPhase",
    "BattlePhase",
    "CheckTiming",
    "CheckChain",
    "SummonChance",
    "Location",
    "Selection",
    "LockOn",
]

MENU_ACT_LABELS: Dict[str, str] = {
    "Null": tr("prompt_kind.Null"),
    "DrawPhase": tr("prompt_kind.DrawPhase"),
    "MainPhase": tr("prompt_kind.MainPhase"),
    "BattlePhase": tr("prompt_kind.BattlePhase"),
    "CheckTiming": tr("prompt_kind.CheckTiming"),
    "CheckChain": tr("prompt_kind.CheckChain"),
    "SummonChance": tr("prompt_kind.SummonChance"),
    "Location": tr("prompt_kind.Location"),
    "Selection": tr("prompt_kind.Selection"),
    "LockOn": tr("prompt_kind.LockOn"),
}

# YgomGame.Duel.Engine.Phase
MD_PHASES: List[str] = [
    "Draw",
    "Standby",
    "Main1",
    "Battle",
    "Main2",
    "End",
    "Null",
]

MD_PHASE_SHORT: Dict[int, str] = {
    0: "DP",
    1: "SP",
    2: "M1",
    3: "BP",
    4: "M2",
    5: "EP",
    6: "?",
}

MD_PHASE_LABELS: Dict[int, str] = {
    0: tr("phase.draw"),
    1: tr("phase.standby"),
    2: tr("phase.main1"),
    3: tr("phase.battle"),
    4: tr("phase.main2"),
    5: tr("phase.end"),
    6: tr("phase.unknown"),
}

# YgomGame.Duel.Engine.StepType (Battle Phase steps)
MD_STEP_NAMES: Dict[int, str] = {
    0: "Null",
    1: "Start",
    2: "Battle",
    3: "Damage",
    4: "End",
}

# YgomGame.Duel.Engine.DmgStepType
MD_DMG_STEP_NAMES: Dict[int, str] = {
    0: "Null",
    1: "Start",
    2: "BeforeDamageCalc",
    3: "DamageCalc",
    4: "AfterDamageCalc",
    5: "End",
}

# YgomGame.Duel.Engine.CommandBit
CMD_BITS: List[str] = [
    "Attack",
    "Look",
    "SummonSp",
    "Action",
    "Summon",
    "Reverse",
    "SetMonst",
    "Set",
    "Pendulum",
    "TurnAtk",
    "TurnDef",
    "Surrender",
    "Decide",
    "Draw",
]

CMD_BIT_LABELS: Dict[str, str] = {
    "Attack": tr("command.Attack"),
    "Look": tr("command.Look"),
    "SummonSp": tr("command.SummonSp"),
    "Action": tr("command.Action"),
    "Summon": tr("command.Summon"),
    "Reverse": tr("command.Reverse"),
    "SetMonst": tr("command.SetMonst"),
    "Set": tr("command.Set"),
    "Pendulum": tr("command.Pendulum"),
    "TurnAtk": tr("command.TurnAtk"),
    "TurnDef": tr("command.TurnDef"),
    "Surrender": tr("command.Surrender"),
    "Decide": tr("command.Decide"),
    "Draw": tr("command.Draw"),
}

# YgomGame.Duel.Engine.DialogType
DLG_TYPES: List[str] = [
    "Ok",
    "Info",
    "Confirm",
    "YesNo",
    "Effect",
    "Sort",
    "Select",
    "Phase",
    "SelType",
    "SelAttr",
    "SelStand",
    "SelCoin",
    "SelDice",
    "SelNum",
    "Final",
    "Result",
    "Discard",
    "Ritual",
    "Update",
    "Close",
]

DLG_TYPE_LABELS: Dict[str, str] = {
    "Ok": tr("dialog.Ok"),
    "Info": tr("dialog.Info"),
    "Confirm": tr("dialog.Confirm"),
    "YesNo": tr("dialog.YesNo"),
    "Effect": tr("dialog.Effect"),
    "Sort": tr("dialog.Sort"),
    "Select": tr("dialog.Select"),
    "Phase": tr("dialog.Phase"),
    "SelType": tr("dialog.SelType"),
    "SelAttr": tr("dialog.SelAttr"),
    "SelStand": tr("dialog.SelStand"),
    "SelCoin": tr("dialog.SelCoin"),
    "SelDice": tr("dialog.SelDice"),
    "SelNum": tr("dialog.SelNum"),
    "Final": tr("dialog.Final"),
    "Result": tr("dialog.Result"),
    "Discard": tr("dialog.Discard"),
    "Ritual": tr("dialog.Ritual"),
    "Update": tr("dialog.Update"),
    "Close": tr("dialog.Close"),
}

# YgomGame.Duel.Engine.ListType
LIST_TYPES: List[str] = [
    "Null",
    "Fusion",
    "Deck",
    "Grave",
    "Exclude",
    "View",
    "Select",
    "SelectMax",
    "Selectable",
    "SelectableMax",
    "SelUpTo",
    "SelUpToMax",
    "SelFree",
    "SelFreeMax",
    "BlindSelect",
    "AutoSelect",
    "SelAllCard",
    "SelAllDeck",
    "SelAllMonst",
    "SelAllMonst2",
    "SelAllGadget",
    "SelAllIndeck",
    "SelAllGunkan",
    "SelAllNormal",
    "SelAllNormal2",
    "SelAllArtmage",
    "SelAllCardsWithoutChain",
]

# Master Duel Engine Position IDs (0..18)
POS_MZONE_START = 0
POS_MZONE_END = 4
POS_EMZ_LEFT = 5
POS_EMZ_RIGHT = 6
POS_SZONE_START = 7
POS_SZONE_END = 11
POS_FIELD = 12
POS_HAND = 13
POS_EXTRA = 14
POS_DECK = 15
POS_GRAVE = 16
POS_EXCLUDE = 17
POS_COUNT = 19

# Activate confirmation toggle modes (Auto / Off / On)
ACTIVATE_CONFIRM_MODES: Dict[int, str] = {
    0: "Auto",
    1: "Off",
    2: "On",
}

# YGOPro CardDB constants (used by carddb.py and compact_view.py)
TYPE_MONSTER = 0x1
TYPE_SPELL = 0x2
TYPE_TRAP = 0x4
TYPE_NORMAL = 0x10
TYPE_EFFECT = 0x20
TYPE_FUSION = 0x40
TYPE_RITUAL = 0x80
TYPE_TUNER = 0x1000
TYPE_SYNCHRO = 0x2000
TYPE_TOKEN = 0x4000
TYPE_QUICKPLAY = 0x10000
TYPE_CONTINUOUS = 0x20000
TYPE_EQUIP = 0x40000
TYPE_FIELD = 0x80000
TYPE_COUNTER = 0x100000
TYPE_FLIP = 0x200000
TYPE_XYZ = 0x800000
TYPE_PENDULUM = 0x1000000
TYPE_LINK = 0x4000000
TYPES_EXTRA_DECK = TYPE_FUSION | TYPE_SYNCHRO | TYPE_XYZ | TYPE_LINK

ATTRIBUTE_NAMES: Dict[int, str] = {
    0x01: tr("attribute.earth"),
    0x02: tr("attribute.water"),
    0x04: tr("attribute.fire"),
    0x08: tr("attribute.wind"),
    0x10: tr("attribute.light"),
    0x20: tr("attribute.dark"),
    0x40: tr("attribute.divine"),
}

RACE_NAMES: Dict[int, str] = {
    0x1: tr("race.warrior"),
    0x2: tr("race.spellcaster"),
    0x4: tr("race.fairy"),
    0x8: tr("race.fiend"),
    0x10: tr("race.zombie"),
    0x20: tr("race.machine"),
    0x40: tr("race.aqua"),
    0x80: tr("race.pyro"),
    0x100: tr("race.rock"),
    0x200: tr("race.winged_beast"),
    0x400: tr("race.plant"),
    0x800: tr("race.insect"),
    0x1000: tr("race.thunder"),
    0x2000: tr("race.dragon"),
    0x4000: tr("race.beast"),
    0x8000: tr("race.beast_warrior"),
    0x10000: tr("race.dinosaur"),
    0x20000: tr("race.fish"),
    0x40000: tr("race.sea_serpent"),
    0x80000: tr("race.reptile"),
    0x100000: tr("race.psychic"),
    0x200000: tr("race.divine_beast"),
    0x400000: tr("race.creator_god"),
    0x800000: tr("race.wyrm"),
    0x1000000: tr("race.cyberse"),
    0x2000000: tr("race.illusion"),
}


def decode_cmd_bits(mask: int) -> List[str]:
    if not isinstance(mask, int) or mask <= 0:
        return []
    return [CMD_BITS[i] for i in range(len(CMD_BITS)) if (mask & (1 << i))]


def decode_movable_phases(mask: int) -> List[int]:
    if not isinstance(mask, int) or mask <= 0:
        return []
    return [i for i in range(len(MD_PHASES) - 1) if (mask & (1 << i))]


ZONE_NAMES: Dict[int, str] = {
    POS_FIELD: "field",
    POS_HAND: "hand",
    POS_EXTRA: "extra",
    POS_DECK: "deck",
    POS_GRAVE: "graveyard",
    POS_EXCLUDE: "banished",
}


def pos_short_label(pos_id: int, is_mine: bool = True) -> str:
    if pos_id == POS_EMZ_LEFT:
        return tr("zone.emz_left")
    if pos_id == POS_EMZ_RIGHT:
        return tr("zone.emz_right")
    if 0 <= pos_id <= 4:
        zone = f"M{pos_id}"
    elif 7 <= pos_id <= 11:
        zone = f"S{pos_id - 7}"
    elif pos_id in ZONE_NAMES:
        zone = tr(f"zone.{ZONE_NAMES[pos_id]}")
    else:
        zone = f"Pos{pos_id}"
    return tr("zone.mine" if is_mine else "zone.opponent", zone=zone)


def decode_pos_mask(mask: int, is_mine: bool = True) -> List[Dict[str, object]]:
    """Decode Master Duel posMask bitmask into human-readable zone descriptors."""
    out: List[Dict[str, object]] = []
    if not isinstance(mask, int) or mask <= 0:
        return out
    for bit in range(13):
        if mask & (1 << bit):
            out.append({
                "pos_id": bit,
                "label": pos_short_label(bit, is_mine=is_mine),
            })
    return out
