"""Constants and enums for Yu-Gi-Oh! Master Duel IL2CPP Engine & YGOPro CardDB."""

from __future__ import annotations

from typing import Dict, List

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

MENU_ACT_CN: Dict[str, str] = {
    "Null": "等待中",
    "DrawPhase": "抽卡阶段操作",
    "MainPhase": "主要阶段自由行动",
    "BattlePhase": "战斗阶段行动",
    "CheckTiming": "时点确认(可发动效果)",
    "CheckChain": "连锁确认(可连锁发动)",
    "SummonChance": "召唤机会(特召/响应)",
    "Location": "选择放置格子",
    "Selection": "列表选卡",
    "LockOn": "选择场上目标",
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

MD_PHASE_CN: Dict[int, str] = {
    0: "抽卡阶段(DP)",
    1: "准备阶段(SP)",
    2: "主要阶段1(M1)",
    3: "战斗阶段(BP)",
    4: "主要阶段2(M2)",
    5: "结束阶段(EP)",
    6: "未知阶段",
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

CMD_BIT_CN: Dict[str, str] = {
    "Attack": "攻击",
    "Look": "查看",
    "SummonSp": "特召",
    "Action": "发动",
    "Summon": "通召",
    "Reverse": "反转召唤",
    "SetMonst": "里守盖放",
    "Set": "盖放魔陷",
    "Pendulum": "灵摆刻度",
    "TurnAtk": "转攻表",
    "TurnDef": "转守表",
    "Surrender": "投降",
    "Decide": "选定目标",
    "Draw": "抽卡",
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

DLG_TYPE_CN: Dict[str, str] = {
    "Ok": "确认提示",
    "Info": "信息提示",
    "Confirm": "确认对话框",
    "YesNo": "是否确认(Yes/No)",
    "Effect": "选择发动效果",
    "Sort": "排序卡片",
    "Select": "选择选项",
    "Phase": "阶段选择",
    "SelType": "宣言种族",
    "SelAttr": "宣言属性",
    "SelStand": "选择表示形式",
    "SelCoin": "猜硬币",
    "SelDice": "掷骰子",
    "SelNum": "选择数字",
    "Final": "终局确认",
    "Result": "结果确认",
    "Discard": "舍弃手牌",
    "Ritual": "仪式召唤素材",
    "Update": "更新",
    "Close": "关闭",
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
    0x01: "地",
    0x02: "水",
    0x04: "炎",
    0x08: "风",
    0x10: "光",
    0x20: "暗",
    0x40: "神",
}

RACE_NAMES: Dict[int, str] = {
    0x1: "战士",
    0x2: "魔法师",
    0x4: "天使",
    0x8: "恶魔",
    0x10: "不死",
    0x20: "机械",
    0x40: "水",
    0x80: "炎",
    0x100: "岩石",
    0x200: "鸟兽",
    0x400: "植物",
    0x800: "昆虫",
    0x1000: "雷",
    0x2000: "龙",
    0x4000: "兽",
    0x8000: "兽战士",
    0x10000: "恐龙",
    0x20000: "鱼",
    0x40000: "海龙",
    0x80000: "爬虫类",
    0x100000: "念动力",
    0x200000: "幻神兽",
    0x400000: "创造神",
    0x800000: "幻龙",
    0x1000000: "电子界",
    0x2000000: "幻想魔",
}


def decode_cmd_bits(mask: int) -> List[str]:
    if not isinstance(mask, int) or mask <= 0:
        return []
    return [CMD_BITS[i] for i in range(len(CMD_BITS)) if (mask & (1 << i))]


def decode_movable_phases(mask: int) -> List[int]:
    if not isinstance(mask, int) or mask <= 0:
        return []
    return [i for i in range(len(MD_PHASES) - 1) if (mask & (1 << i))]


def pos_short_label(pos_id: int, is_mine: bool = True) -> str:
    prefix = "我" if is_mine else "敌"
    if 0 <= pos_id <= 4:
        return f"{prefix}M{pos_id}"
    if pos_id == 5:
        return "EMZ左"
    if pos_id == 6:
        return "EMZ右"
    if 7 <= pos_id <= 11:
        return f"{prefix}S{pos_id - 7}"
    if pos_id == 12:
        return f"{prefix}场地"
    if pos_id == 13:
        return f"{prefix}手"
    if pos_id == 14:
        return f"{prefix}额"
    if pos_id == 15:
        return f"{prefix}牌"
    if pos_id == 16:
        return f"{prefix}墓"
    if pos_id == 17:
        return f"{prefix}除"
    return f"{prefix}Pos{pos_id}"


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
