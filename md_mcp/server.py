"""Zero-dependency stdio MCP Server (JSON-RPC 2.0) for Yu-Gi-Oh! Master Duel."""

from __future__ import annotations

import json
import sys
import time
from typing import Any, Dict, List, Optional

from . import __version__
from .actuator import MasterDuelActuator
from .carddb import CardDB
from .compact_view import CompactViewManager
from .deck import (
    DeckManager,
    format_account_summary,
    format_card_check,
    format_deck_detail,
    format_editor_state,
    format_inventory_search,
)
from .launcher import close_game, launch_game
from .reader import MasterDuelReader
from .ui_tree import format_ui_snapshot

TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "md_status",
        "description": (
            "检查本地《游戏王：大师决斗》(masterduel.exe) 运行状态、当前界面、是否处于决斗中、"
            "Solo/联机模式以及当前是否有待处理的操作时点。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "md_get_board",
        "description": (
            "读取当前《大师决斗》完整局面（超紧凑中文视图）：回合/阶段/LP/倒计时/连锁开关、"
            "敌我场上/手牌/墓地/除外区/牌库数、当前连锁、首见卡效果速览（同局去重），"
            "以及当前所有合法操作、选格、选目标、列表选卡或时点/连锁确认提示。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_extra": {
                    "type": "boolean",
                    "description": "是否列出我方额外卡组清单（默认 false）。",
                    "default": False,
                },
                "reset_seen": {
                    "type": "boolean",
                    "description": "是否清空本局已看卡缓存并重新展示所有可见卡效果速览（默认 false）。",
                    "default": False,
                },
                "include_json": {
                    "type": "boolean",
                    "description": "是否附加结构化 JSON 数据（默认 false，仅返回紧凑中文视图以节省 token）。",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_wait_timing",
        "description": (
            "阻塞监听《大师决斗》直到出现新的玩家可操作时点（如主要阶段行动、战斗阶段、连锁确认 CheckChain、"
            "时点确认 CheckTiming、召唤机会、选格 Location、选目标 LockOn、列表选卡 Selection、弹窗或决斗结束），"
            "触发后立即返回最新紧凑中文局面与待决操作列表。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_sec": {
                    "type": "number",
                    "description": "最长等待秒数（默认 30，最大 180）。",
                    "default": 30,
                },
                "poll_ms": {
                    "type": "integer",
                    "description": "轮询间隔毫秒数（默认 150，最小 50）。",
                    "default": 150,
                },
                "wait_for_change": {
                    "type": "boolean",
                    "description": "若当前已处于待操作状态，是否等待状态变化到下一个新时点再返回（默认 true）。",
                    "default": True,
                },
                "include_extra": {
                    "type": "boolean",
                    "description": "返回盘面时是否附带我方额外卡组（默认 false）。",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_get_card",
        "description": (
            "查询游戏王中文卡片完整信息（卡名、类型、星级/阶级/Link、攻守、完整中文效果文本）。"
            "支持按 Master Duel cid、YGOPro 8位卡密或中文关键字查询。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "MD cid（如 '13671'）、8位卡密（如 '63166095'）或中文关键字（如 '交闪'）。",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数（默认 5，最大 20）。",
                    "default": 5,
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "md_act",
        "description": (
            "在《大师决斗》中执行当前待决操作列表中的指定动作（纯外部前台 Win32 点击 + 点击前内存指针校验，0内存写入）。"
            "支持单选（index）、列表多选（indices）或取消/过时点（cancel=true 或 index=-1）。"
            "执行后默认自动等待动画结束并直接返回下一个待处理时点的紧凑中文盘面。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": "要执行的选项编号（对应 md_get_board 待决列表中的序号；传 -1 表示取消/不发动）。",
                },
                "indices": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "用于 SELECT_LIST（支持传 [] 表示 min_select=0 直接确认）、SELECT_TARGET 或多选弹窗（pullDown/coin/dice）时传入多个选项编号（如 [0, 1]）。",
                },
                "search_text": {
                    "type": "string",
                    "description": "用于卡片宣言（CardDeclare，如精神污染/真实之名/抹杀之指名者等）在卡名搜索框中输入并筛选目标卡名；支持中文或英文卡名，可省略 index 自动选择首个匹配结果。",
                },
                "cancel": {
                    "type": "boolean",
                    "description": "是否取消/跳过当前可选时点或弹窗（默认 false）。",
                    "default": False,
                },
                "place": {
                    "type": "string",
                    "description": "可选：预先指定这张卡随后要放的格子（按盘面标签：M0-M4、S0-S4、场地、EMZ左、EMZ右；敌方格子加前缀，如 敌M2）。仅当紧接着出现同一张卡的选格时点时自动点击，否则原样停下返回盘面。",
                },
                "position": {
                    "type": "string",
                    "enum": ["atk", "def", "set"],
                    "description": "可选：预先指定这张卡随后的表示形式（atk 表侧攻击 / def 表侧守备 / set 里侧守备），可与 place 同时给出，规则同上。",
                },
                "wait_next": {
                    "type": "boolean",
                    "description": "执行后是否自动等待游戏推进到下一个待操作时点再返回盘面（默认 true；给出 place/position 时固定为 true）。",
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": "等待下一个时点的最长秒数（默认 12，最大 60；给出 place/position 时按每步计算，全程约 60 秒封顶）。",
                    "default": 12,
                },
                "include_extra": {
                    "type": "boolean",
                    "description": "返回新盘面时是否附带我方额外卡组（默认 false）。",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_set_chain_mode",
        "description": (
            "切换《大师决斗》决斗内连锁时点确认开关模式（auto / on / off）。"
            "注意：需在 Master Duel 决斗设置中将「发动确认」设为「切换」时按钮才可点击交互。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["auto", "on", "off"],
                    "description": "目标模式：auto、on 或 off。",
                }
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
    },
    {
        "name": "md_ui_state",
        "description": (
            "零 OCR 读取当前《大师决斗》全域 Unity 界面状态：当前顶层页面、页面栈、弹窗栈、可见画面正文，"
            "以及所有可点击活跃按钮的编号清单（支持主大厅、Solo 关卡、排位/休闲匹配、掷硬币先攻后攻选择、"
            "结算页、奖励/每日登录弹窗、设置菜单、断线/错误确认弹窗等）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_json": {
                    "type": "boolean",
                    "description": "是否附加结构化 JSON 数据（默认 false）。",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_ui_click",
        "description": (
            "在《大师决斗》当前局外界面或弹窗中点击指定按钮（纯外部 Win32 点击 + 指针悬停校验，0 内存写入）。"
            "支持按 md_ui_state 返回的按钮编号 index 点击，或按按钮中文文本/节点名关键字 match 模糊匹配点击"
            "（如 '玩'、'确认'、'返回'、'先攻'、'后攻'、'SOLO'、'DUEL'），点击后默认等待界面切换并返回新界面按钮清单。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": "要点击的按钮编号（对应 md_ui_state 返回的按钮序号）。",
                },
                "match": {
                    "type": "string",
                    "description": "按按钮文案或 GameObject 路径关键字匹配点击（如 '玩'、'确认'、'返回'）。",
                },
                "wait_change": {
                    "type": "boolean",
                    "description": "点击后是否自动等待界面切换完成并返回最新界面状态（默认 true）。",
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": "等待界面切换的最长秒数（默认 10，最大 45）。",
                    "default": 10,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_surrender",
        "description": (
            "在当前《大师决斗》对局中安全执行投降：自动打开左上角局内菜单 → 点击「投降」→ 点击二次确认弹窗「是」，"
            "并等待决斗结束结算按钮就绪。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_end": {
                    "type": "boolean",
                    "description": "是否等待决斗结束结算按钮就绪（默认 true）。",
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": "等待结算就绪的最长秒数（默认 15，最大 45）。",
                    "default": 15,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_reset_seen",
        "description": "清空当前对局的“已见卡片效果”去重缓存，下次调用 md_get_board 会重新输出所有可见卡的效果速览。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "md_screenshot",
        "description": (
            "截取当前《大师决斗》游戏窗口画面，以 MCP 原生图片形式直接返回给模型查看，"
            "同时附带窗口客户端分辨率、截图尺寸、当前顶层界面与坐标系说明（支持可选叠加 0.1~0.9 归一化网格以辅助自定义点击）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["jpeg", "png"],
                    "description": "图片格式：jpeg（默认，体积小速度快）或 png（无损）。",
                    "default": "jpeg",
                },
                "quality": {
                    "type": "integer",
                    "description": "JPEG 质量 40~95（默认 82）。",
                    "default": 82,
                },
                "max_width": {
                    "type": "integer",
                    "description": "最大输出宽度像素（默认 1280；传 0 保持原始客户端分辨率）。",
                    "default": 1280,
                },
                "grid": {
                    "type": "boolean",
                    "description": "是否在截图中叠加 0.1~0.9 归一化参考网格与刻度（默认 false）。",
                    "default": False,
                },
                "save_path": {
                    "type": "string",
                    "description": "可选：同时将截图保存到指定本地文件路径。",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_custom_input",
        "description": (
            "向《大师决斗》游戏窗口发送自定义鼠标或键盘操作（左键点击/右键点击/双击/移动/拖拽/滚轮/按键组合/输入文本）。"
            "所有坐标均强制钳制在游戏客户端窗口内部，防止误点窗口外桌面。"
            "默认自动识别坐标：x,y ∈ [0,1] 按截图左上角归一化坐标处理，否则按客户端左上角像素坐标处理；"
            "也可显式指定 coord_mode='unity_px' 匹配 md_ui_state 的 @(x,y) 坐标。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "click",
                        "right_click",
                        "double_click",
                        "move",
                        "drag",
                        "scroll",
                        "key",
                        "type_text",
                    ],
                    "description": "要执行的输入动作类型。",
                },
                "x": {
                    "type": "number",
                    "description": "目标 X 坐标（归一化 0~1 或像素坐标，click/right_click/double_click/move/drag 必填）。",
                },
                "y": {
                    "type": "number",
                    "description": "目标 Y 坐标（归一化 0~1 或像素坐标）。",
                },
                "x2": {
                    "type": "number",
                    "description": "drag 动作的终点 X 坐标。",
                },
                "y2": {
                    "type": "number",
                    "description": "drag 动作的终点 Y 坐标。",
                },
                "coord_mode": {
                    "type": "string",
                    "enum": ["auto", "normalized", "client_px", "image_px", "unity_px"],
                    "description": "坐标系模式（默认 auto）。",
                    "default": "auto",
                },
                "ref_width": {
                    "type": "integer",
                    "description": "coord_mode='image_px' 时的参考截图宽度。",
                },
                "ref_height": {
                    "type": "integer",
                    "description": "coord_mode='image_px' 时的参考截图高度。",
                },
                "delta": {
                    "type": "integer",
                    "description": "scroll 滚轮格数（正数向上滚，负数向下滚，如 -3 / 3）。",
                    "default": 0,
                },
                "steps": {
                    "type": "integer",
                    "description": "scroll 重复步数（默认 1）。",
                    "default": 1,
                },
                "key": {
                    "type": "string",
                    "description": "key 动作的按键或组合键（如 'ESC'、'ENTER'、'BACKSPACE'、'CTRL+A'、'UP'）。",
                },
                "text": {
                    "type": "string",
                    "description": "type_text 动作要输入的文本（支持中英文 Unicode；若同时传 x,y 会先点击聚焦再输入）。",
                },
                "hold_ms": {
                    "type": "integer",
                    "description": "鼠标/按键按下持续毫秒数（默认 50）。",
                    "default": 50,
                },
                "post_wait_ms": {
                    "type": "integer",
                    "description": "动作完成后等待毫秒数（默认 350）。",
                    "default": 350,
                },
                "include_ui": {
                    "type": "boolean",
                    "description": "执行后是否附带最新零 OCR UI 状态摘要（默认 true）。",
                    "default": True,
                },
                "include_screenshot": {
                    "type": "boolean",
                    "description": "执行后是否同时附带一张最新窗口截图（默认 false）。",
                    "default": False,
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "md_launch_game",
        "description": (
            "启动《游戏王：大师决斗》（通过 Steam URI steam://rungameid/1449850，若 Steam 未运行会自动静默拉起），"
            "并等待进程、窗口与 Unity/IL2CPP 就绪；可选自动点过标题界面进入主大厅。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_ready": {
                    "type": "boolean",
                    "description": "是否等待窗口与 Unity 界面栈就绪（默认 true）。",
                    "default": True,
                },
                "skip_title": {
                    "type": "boolean",
                    "description": "若停在标题/开始界面是否自动点击进入大厅（默认 true；不会自动关闭登录奖励弹窗）。",
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": "最长等待秒数（默认 90，最大 180）。",
                    "default": 90,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_close_game",
        "description": (
            "安全关闭《游戏王：大师决斗》：先断开只读内存读取连接，再向游戏窗口发送 WM_CLOSE 优雅退出；"
            "若超时未退出或指定 force=true 则强制结束 masterduel.exe 进程。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "force": {
                    "type": "boolean",
                    "description": "是否直接强制结束进程（默认 false，先尝试优雅关闭）。",
                    "default": False,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": "优雅关闭最长等待秒数（默认 10，最大 30）。",
                    "default": 10,
                },
                "fallback_force": {
                    "type": "boolean",
                    "description": "优雅关闭超时后是否自动回退强杀进程（默认 true）。",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_list",
        "description": (
            "只读读取当前账号的资源与全量卡组目录（可在大厅或任意界面调用）："
            "返回当前游戏语言、宝石、N/R/SR/UR 尘、持有唯一卡数，以及全部卡组 ID/名称/规则/主卡组标记与已缓存卡数/违规数。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_json": {
                    "type": "boolean",
                    "description": "是否附加结构化 JSON 数据（默认 false）。",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_detail",
        "description": (
            "读取指定卡组（或当前正在编辑的卡组 / 账号默认主卡组）的完整主卡组与额外卡组清单，"
            "附带中英文卡名、稀有度、持有数、实时禁限表标记（[禁]/[限1]/[准限2]）以及合法性体检与缺卡合成所需尘数。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "deck": {
                    "type": "string",
                    "description": "可选：卡组 ID 或卡组名称关键字；留空默认读取当前编辑中的卡组或账号主卡组。",
                },
                "include_json": {
                    "type": "boolean",
                    "description": "是否附加结构化 JSON 数据（默认 false）。",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_card_inventory",
        "description": (
            "查询当前账号持卡库（或全卡库）及实时禁限表/稀有度/可分解数；"
            "支持关键字搜索（query）或批量核对一组卡名/cid/卡密（queries，适合组卡前快速核对持卡与造价）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "关键字搜索（支持中文名、当前游戏语言卡名、MD cid 或 8位卡密；可留空按稀有度列出）。",
                    "default": "",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：批量核对的卡片列表（传入此项时执行批量核对并返回每张卡的持有/禁限/合成尘信息）。",
                },
                "rarity": {
                    "type": "string",
                    "enum": ["N", "R", "SR", "UR"],
                    "description": "可选：按稀有度筛选。",
                },
                "owned_only": {
                    "type": "boolean",
                    "description": "是否仅搜索已持有卡片（默认 true；传 false 可查全卡库）。",
                    "default": True,
                },
                "dismantleable_only": {
                    "type": "boolean",
                    "description": "是否仅筛选可分解卡片（默认 false）。",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "搜索最多返回条数（默认 30，最大 100）。",
                    "default": 30,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_edit_state",
        "description": (
            "读取当前卡组编辑器（DeckEditViewController2）实时界面状态："
            "当前编辑卡组与实时禁限体检、搜索关键词、未持有卡显示开关、右侧卡池当前可见卡片清单（含 cid/持有数/坐标）、"
            "左侧详情栏选中卡与生成/分解/加减按钮可用性，以及实时各稀有度尘余额。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_json": {
                    "type": "boolean",
                    "description": "是否附加结构化 JSON 数据（默认 false）。",
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_edit_act",
        "description": (
            "在《大师决斗》中执行高层指针校验卡组管理与编辑操作（纯外部 Win32 点击，0 内存写入）："
            "支持卡组级生命周期管理：open_deck、create_deck（新建空卡组）、copy_deck（复制卡组）、"
            "delete_deck（删除卡组，需 confirm=true）、rename_deck（重命名）、reset_deck（清空当前卡组，需 confirm=true）、"
            "set_active_deck（设为排位/标准主出战卡组）、sync_deck（传入 cards 列表或 YDK 文本一键 diff 并批量同步，需 confirm=true）、"
            "dismantle_excess（一键分解全部 >3 张多余卡，需 confirm=true）；"
            "以及编辑器内单卡操作：search（跨语言自动搜索）、clear_search、toggle_unowned、add_card、remove_card、"
            "clear_illegal（一键移除违规/超限/未持有卡）、select_card、craft_card / dismantle_card（需 confirm=true）、save、exit。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "open_deck",
                        "create_deck",
                        "copy_deck",
                        "delete_deck",
                        "rename_deck",
                        "reset_deck",
                        "set_active_deck",
                        "sync_deck",
                        "dismantle_excess",
                        "search",
                        "clear_search",
                        "toggle_unowned",
                        "add_card",
                        "remove_card",
                        "clear_illegal",
                        "select_card",
                        "craft_card",
                        "dismantle_card",
                        "save",
                        "exit",
                    ],
                    "description": "要执行的卡组管理或编辑动作。",
                },
                "deck": {
                    "type": "string",
                    "description": "open_deck / copy_deck / delete_deck / set_active_deck 时指定的卡组 ID 或卡组名称关键字。",
                },
                "name": {
                    "type": "string",
                    "description": "rename_deck / create_deck / copy_deck 时设置的新卡组名称。",
                },
                "card": {
                    "type": "string",
                    "description": "add_card / remove_card / select_card / craft_card / dismantle_card 的目标卡（支持中文名/英文名/cid/卡密）。",
                },
                "cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "sync_deck 的目标卡表列表（如 ['3x 灰流丽', '1x 增殖的G', '15635']）。",
                },
                "ydk": {
                    "type": "string",
                    "description": "sync_deck 的标准 YDK 文本（含 #main / #extra，每行一张卡密/CID/卡名）。",
                },
                "query": {
                    "type": "string",
                    "description": "search 动作的搜索关键词（支持中英文名或 cid）。",
                },
                "count": {
                    "type": "integer",
                    "description": "add_card / remove_card / craft_card / dismantle_card 的张数（默认 1）。",
                    "default": 1,
                },
                "show_unowned": {
                    "type": "boolean",
                    "description": "toggle_unowned 动作的目标状态（true=显示未持有，false=仅显示已持有；省略则切换）。",
                },
                "allow_unowned": {
                    "type": "boolean",
                    "description": "add_card / sync_deck 时若未持有是否允许加入卡组占位（默认 true）。",
                    "default": True,
                },
                "confirm": {
                    "type": "boolean",
                    "description": "高影响动作（delete_deck / reset_deck / sync_deck / dismantle_excess / craft_card / dismantle_card）的安全确认开关（默认 false 仅返回预览，传 true 才真正执行）。",
                    "default": False,
                },
                "discard": {
                    "type": "boolean",
                    "description": "exit 时若有未保存更改是否确认放弃保存（默认 false，遇提示时停下报告）。",
                    "default": False,
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


class MasterDuelMCPServer:
    """Handles MCP tool calls with persistent reader & per-duel compact view cache."""

    def __init__(self) -> None:
        self.db = CardDB()
        self.reader = MasterDuelReader(carddb=self.db)
        self.actuator = MasterDuelActuator(self.reader)
        self.deck = DeckManager(self.reader, self.actuator, self.db)
        self.view = CompactViewManager()
        self._last_prompt_sig: str = ""
        self._last_fast_sig: str = ""

    def close(self) -> None:
        self.reader.close()
        self.db.close()

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            if name == "md_status":
                return self._tool_status()
            if name == "md_get_board":
                return self._tool_get_board(args)
            if name == "md_wait_timing":
                return self._tool_wait_timing(args)
            if name == "md_get_card":
                return self._tool_get_card(args)
            if name == "md_act":
                return self._tool_act(args)
            if name == "md_set_chain_mode":
                res = self.actuator.set_chain_mode(str(args.get("mode", "")))
                msg = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
                if res.steps:
                    msg += f" | 步骤: {' -> '.join(res.steps)}"
                return self._text_result(msg) if res.ok else self._error_result(msg)
            if name == "md_ui_state":
                return self._tool_ui_state(args)
            if name == "md_ui_click":
                return self._tool_ui_click(args)
            if name == "md_surrender":
                return self._tool_surrender(args)
            if name == "md_reset_seen":
                self.view.reset()
                return self._text_result("已清空本局卡片效果去重缓存。")
            if name == "md_screenshot":
                return self._tool_screenshot(args)
            if name == "md_custom_input":
                return self._tool_custom_input(args)
            if name == "md_launch_game":
                return self._tool_launch_game(args)
            if name == "md_close_game":
                return self._tool_close_game(args)
            if name == "md_deck_list":
                return self._tool_deck_list(args)
            if name == "md_deck_detail":
                return self._tool_deck_detail(args)
            if name == "md_card_inventory":
                return self._tool_card_inventory(args)
            if name == "md_deck_edit_state":
                return self._tool_deck_edit_state(args)
            if name == "md_deck_edit_act":
                return self._tool_deck_edit_act(args)
            return self._error_result(f"未知工具: {name}")
        except Exception as exc:
            return self._error_result(f"工具 {name} 执行异常: {exc}")

    def _text_result(self, text: str) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "isError": False}

    def _image_text_result(self, data_b64: str, mime_type: str, text: str) -> Dict[str, Any]:
        return {
            "content": [
                {"type": "image", "data": data_b64, "mimeType": mime_type},
                {"type": "text", "text": text},
            ],
            "isError": False,
        }

    def _error_result(self, text: str) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "isError": True}

    def _tool_screenshot(self, args: Dict[str, Any]) -> Dict[str, Any]:
        fmt = str(args.get("format", "jpeg")).lower()
        quality = max(40, min(95, int(args.get("quality", 82))))
        max_width = int(args.get("max_width", 1280))
        if max_width != 0:
            max_width = max(320, min(2560, max_width))
        grid = bool(args.get("grid", False))
        save_path = args.get("save_path")
        if save_path is not None:
            save_path = str(save_path).strip() or None

        shot = self.actuator.screenshot(
            fmt=fmt, quality=quality, max_width=max_width, grid=grid, save_path=save_path
        )
        if not shot.ok:
            return self._error_result(f"[FAIL] 截图失败: {shot.error}")

        top_view = ""
        try:
            ui = self.actuator.read_ui()
            if ui.connected:
                top_view = f" | 当前界面: {ui.top_view}"
        except Exception:
            pass
        saved_note = f" | 已保存: {shot.saved_path}" if shot.saved_path else ""
        grid_note = " | 已叠加 0.1~0.9 网格" if grid else ""
        caption = (
            f"[OK] Master Duel 截图 ({shot.mime_type}, {len(shot.raw_bytes) // 1024} KB, {shot.method})\n"
            f"窗口客户端尺寸: {shot.client_width}x{shot.client_height} | "
            f"截图尺寸: {shot.image_width}x{shot.image_height}{top_view}{grid_note}{saved_note}\n"
            f"坐标说明: 调用 md_custom_input 时可直接传归一化坐标 x,y ∈ [0,1]（左上角 0,0，右下角 1,1），"
            f"或客户端像素坐标（左上角原点）。"
        )
        return self._image_text_result(shot.data_b64, shot.mime_type, caption)

    def _tool_custom_input(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action", "")).strip().lower()
        res = self.actuator.custom_input(
            action=action,
            x=float(args["x"]) if args.get("x") is not None else None,
            y=float(args["y"]) if args.get("y") is not None else None,
            x2=float(args["x2"]) if args.get("x2") is not None else None,
            y2=float(args["y2"]) if args.get("y2") is not None else None,
            coord_mode=str(args.get("coord_mode", "auto")),
            ref_width=int(args["ref_width"]) if args.get("ref_width") is not None else None,
            ref_height=int(args["ref_height"]) if args.get("ref_height") is not None else None,
            delta=int(args.get("delta", 0)),
            steps=max(1, min(20, int(args.get("steps", 1)))),
            key=str(args["key"]) if args.get("key") is not None else None,
            text=str(args["text"]) if args.get("text") is not None else None,
            hold_ms=max(10, min(1000, int(args.get("hold_ms", 50)))),
            post_wait_ms=max(0, min(5000, int(args.get("post_wait_ms", 350)))),
        )
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += f" | 步骤: {' -> '.join(res.steps)}"
        if not res.ok:
            return self._error_result(hdr)

        parts = [hdr]
        if bool(args.get("include_ui", True)):
            try:
                ui = self.actuator.read_ui()
                if ui.connected:
                    parts.append(format_ui_snapshot(ui))
            except Exception:
                pass
        full_text = "\n".join(parts)

        if bool(args.get("include_screenshot", False)):
            shot = self.actuator.screenshot(fmt="jpeg", quality=80, max_width=1280)
            if shot.ok:
                return self._image_text_result(shot.data_b64, shot.mime_type, full_text)
        return self._text_result(full_text)

    def _tool_launch_game(self, args: Dict[str, Any]) -> Dict[str, Any]:
        wait_ready = bool(args.get("wait_ready", True))
        skip_title = bool(args.get("skip_title", True))
        timeout_sec = max(5.0, min(180.0, float(args.get("timeout_sec", 90.0))))
        res = launch_game(
            reader=self.reader,
            actuator=self.actuator,
            wait_ready=wait_ready,
            skip_title=skip_title,
            timeout_sec=timeout_sec,
        )
        lines = [f"[{'OK' if res.ok else 'FAIL'}] {res.message}"]
        if res.pid:
            lines.append(
                f"PID: {res.pid} | 界面: {res.top_view or '(加载中)'} | 耗时: {res.elapsed_sec:.1f}s"
            )
        if res.steps:
            lines.append("步骤: " + " -> ".join(res.steps))
        if res.ok:
            try:
                ui = self.actuator.read_ui()
                if ui.connected:
                    lines.append(format_ui_snapshot(ui))
            except Exception:
                pass
        txt = "\n".join(lines)
        return self._text_result(txt) if res.ok else self._error_result(txt)

    def _tool_close_game(self, args: Dict[str, Any]) -> Dict[str, Any]:
        force = bool(args.get("force", False))
        timeout_sec = max(1.0, min(30.0, float(args.get("timeout_sec", 10.0))))
        fallback_force = bool(args.get("fallback_force", True))
        res = close_game(
            reader=self.reader,
            force=force,
            timeout_sec=timeout_sec,
            fallback_force=fallback_force,
        )
        lines = [f"[{'OK' if res.ok else 'FAIL'}] {res.message}"]
        if res.steps:
            lines.append("步骤: " + " -> ".join(res.steps))
        txt = "\n".join(lines)
        return self._text_result(txt) if res.ok else self._error_result(txt)

    def _tool_deck_list(self, args: Dict[str, Any]) -> Dict[str, Any]:
        include_json = bool(args.get("include_json", False))
        summary = self.deck.get_account_summary()
        text = format_account_summary(summary)
        if include_json:
            text += "\n\n```json\n" + json.dumps(summary.to_dict(), ensure_ascii=False) + "\n```"
        return self._text_result(text) if summary.connected else self._error_result(text)

    def _tool_deck_detail(self, args: Dict[str, Any]) -> Dict[str, Any]:
        deck_query = args.get("deck")
        if deck_query is not None:
            deck_query = str(deck_query).strip() or None
        include_json = bool(args.get("include_json", False))
        detail = self.deck.get_deck_detail(deck_query=deck_query)
        text = format_deck_detail(detail)
        if include_json:
            text += "\n\n```json\n" + json.dumps(detail.to_dict(), ensure_ascii=False) + "\n```"
        return self._text_result(text) if detail.ok else self._error_result(text)

    def _tool_card_inventory(self, args: Dict[str, Any]) -> Dict[str, Any]:
        queries = args.get("queries")
        if isinstance(queries, list) and queries:
            items = self.deck.check_cards([str(q) for q in queries])
            return self._text_result(format_card_check(items))
        query = str(args.get("query", "") or "")
        rarity = args.get("rarity")
        if rarity is not None:
            rarity = str(rarity).strip().upper() or None
        owned_only = bool(args.get("owned_only", True))
        dismantleable_only = bool(args.get("dismantleable_only", False))
        limit = max(1, min(100, int(args.get("limit", 30))))
        res = self.deck.search_inventory(
            query=query,
            rarity=rarity,
            owned_only=owned_only,
            dismantleable_only=dismantleable_only,
            limit=limit,
        )
        text = format_inventory_search(res)
        return self._text_result(text) if res.ok else self._error_result(text)

    def _tool_deck_edit_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        include_json = bool(args.get("include_json", False))
        st = self.deck.get_editor_state()
        text = format_editor_state(st)
        if include_json:
            text += "\n\n```json\n" + json.dumps(st.to_dict(), ensure_ascii=False) + "\n```"
        return self._text_result(text) if st.ok else self._error_result(text)

    def _tool_deck_edit_act(self, args: Dict[str, Any]) -> Dict[str, Any]:
        action = str(args.get("action", "")).strip().lower()
        raw_cards = args.get("cards")
        cards_list = list(raw_cards) if isinstance(raw_cards, list) else None
        res = self.deck.edit_action(
            action=action,
            deck_query=str(args["deck"]) if args.get("deck") is not None else None,
            query=str(args["query"]) if args.get("query") is not None else None,
            card=str(args["card"]) if args.get("card") is not None else None,
            count=max(1, min(60, int(args.get("count", 1)))),
            show_unowned=bool(args["show_unowned"]) if args.get("show_unowned") is not None else None,
            allow_unowned=bool(args.get("allow_unowned", True)),
            confirm=bool(args.get("confirm", False)),
            discard=bool(args.get("discard", False)),
            name=str(args["name"]) if args.get("name") is not None else None,
            cards=cards_list,
            ydk=str(args["ydk"]) if args.get("ydk") is not None else None,
        )
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += f" | 步骤: {' -> '.join(res.steps)}"
        if res.editor_state is not None and res.editor_state.in_editor:
            full = f"{hdr}\n{format_editor_state(res.editor_state)}"
        else:
            full = hdr
        return self._text_result(full) if res.ok else self._error_result(full)

    def _tool_status(self) -> Dict[str, Any]:
        snap = self.reader.read_snapshot()
        ui = self.actuator.read_ui() if snap.connected else None
        ctx = self.reader._ctx
        payload = {
            "connected": snap.connected,
            "pid": snap.pid,
            "class_table_rva": hex(ctx.rva) if ctx is not None else None,
            "rva_source": ctx.rva_source if ctx is not None else None,
            "in_duel": snap.in_duel,
            "work_mode": snap.work_mode,
            "is_online": snap.is_online,
            "top_view": ui.top_view if ui and ui.connected else None,
            "view_stack": ui.content_stack if ui and ui.connected else [v.split(".")[-1] for v in snap.view_stack[-5:]],
            "dialog_stack": ui.dialog_stack if ui and ui.connected else [],
            "turn": snap.turn,
            "phase": snap.phase_name,
            "needs_action": snap.needs_action,
            "act_type": snap.current_act_type_name,
            "prompt_kind": snap.prompt.kind if snap.prompt else None,
            "duel_over": snap.duel_over,
            "error": snap.error or None,
        }
        return self._text_result(json.dumps(payload, ensure_ascii=False, indent=2))

    def _tool_ui_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        include_json = bool(args.get("include_json", False))
        ui = self.actuator.read_ui()
        text = format_ui_snapshot(ui)
        if include_json:
            text += "\n\n```json\n" + json.dumps(ui.to_dict(), ensure_ascii=False) + "\n```"
        return self._text_result(text) if ui.connected else self._error_result(text)

    def _tool_ui_click(self, args: Dict[str, Any]) -> Dict[str, Any]:
        index = args.get("index")
        if index is not None:
            index = int(index)
        match = args.get("match")
        if match is not None:
            match = str(match)
        wait_change = bool(args.get("wait_change", True))
        timeout_sec = max(0.5, min(45.0, float(args.get("timeout_sec", 10.0))))
        res = self.actuator.click_ui(
            index=index, match=match, wait_change=wait_change, timeout_sec=timeout_sec
        )
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += f" | 步骤: {' -> '.join(res.steps)}"
        if res.ui_snapshot is not None:
            full = f"{hdr}\n{format_ui_snapshot(res.ui_snapshot)}"
        else:
            full = hdr
        return self._text_result(full) if res.ok else self._error_result(full)

    def _tool_surrender(self, args: Dict[str, Any]) -> Dict[str, Any]:
        wait_end = bool(args.get("wait_end", True))
        timeout_sec = max(1.0, min(45.0, float(args.get("timeout_sec", 15.0))))
        res = self.actuator.surrender(wait_end=wait_end, timeout_sec=timeout_sec)
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += f" | 步骤: {' -> '.join(res.steps)}"
        if res.snapshot is not None:
            text, _ = self.view.render(res.snapshot, self.db, include_extra=False, commit_seen=True)
            full = f"{hdr}\n{text}"
        else:
            full = hdr
        return self._text_result(full) if res.ok else self._error_result(full)

    def _tool_get_board(self, args: Dict[str, Any]) -> Dict[str, Any]:
        include_extra = bool(args.get("include_extra", False))
        reset_seen = bool(args.get("reset_seen", False))
        include_json = bool(args.get("include_json", False))
        if reset_seen:
            self.view.reset()
        snap = self.reader.read_snapshot()
        text, _ = self.view.render(snap, self.db, include_extra=include_extra, commit_seen=True)
        if snap.prompt:
            self._last_prompt_sig = snap.prompt.signature
        fast = self.reader.read_fast_timing()
        if fast.get("signature"):
            self._last_fast_sig = str(fast["signature"])
        if include_json:
            text += "\n\n```json\n" + json.dumps(snap.to_dict(), ensure_ascii=False) + "\n```"
        return self._text_result(text)

    def _tool_wait_timing(self, args: Dict[str, Any]) -> Dict[str, Any]:
        timeout_sec = max(1.0, min(180.0, float(args.get("timeout_sec", 30.0))))
        poll_sec = max(0.05, min(1.0, int(args.get("poll_ms", 150)) / 1000.0))
        wait_for_change = bool(args.get("wait_for_change", True))
        include_extra = bool(args.get("include_extra", False))

        started = time.monotonic()
        deadline = started + timeout_sec
        baseline_fast = self.reader.read_fast_timing()
        baseline_sig = str(baseline_fast.get("signature") or "")

        # Immediate return if not waiting for change and already actionable
        if (not wait_for_change) and (
            baseline_fast.get("needs_action") or baseline_fast.get("duel_over")
        ):
            if baseline_fast.get("duel_over") and not baseline_fast.get("duel_end_ready", False):
                duel_over_deadline = min(deadline, time.monotonic() + 8.0)
                while time.monotonic() < duel_over_deadline:
                    time.sleep(poll_sec)
                    fast = self.reader.read_fast_timing()
                    if not fast.get("connected") or not fast.get("in_duel") or fast.get("duel_end_ready", False):
                        baseline_sig = str(fast.get("signature") or baseline_sig)
                        break
            snap = self.reader.read_snapshot()
            text, _ = self.view.render(snap, self.db, include_extra=include_extra, commit_seen=True)
            if snap.prompt:
                self._last_prompt_sig = snap.prompt.signature
            self._last_fast_sig = baseline_sig
            elapsed_ms = int((time.monotonic() - started) * 1000)
            tag = "决斗结束" if baseline_fast.get("duel_over") else "已有待决时点"
            return self._text_result(f"[等待 {elapsed_ms}ms -> {tag}]\n{text}")

        reason = "超时"
        duel_over_since: Optional[float] = None
        last_sig = baseline_sig
        while time.monotonic() < deadline:
            time.sleep(poll_sec)
            fast = self.reader.read_fast_timing()
            sig = str(fast.get("signature") or "")
            if sig:
                last_sig = sig
            if not fast.get("connected"):
                reason = f"未连接({fast.get('error', '')})"
                break
            if not fast.get("in_duel"):
                if baseline_fast.get("in_duel") or duel_over_since is not None:
                    reason = "已退出决斗界面"
                    break
                continue
            if fast.get("duel_over"):
                if fast.get("duel_end_ready", False):
                    reason = "决斗结束(结算就绪)"
                    break
                if duel_over_since is None:
                    duel_over_since = time.monotonic()
                if time.monotonic() - duel_over_since >= 8.0:
                    reason = "决斗结束"
                    break
                continue
            if fast.get("needs_action"):
                if (not wait_for_change) or (sig != baseline_sig and sig != self._last_fast_sig):
                    # Input opens ~50 ms before a list is shown: only accept a prompt that reads the same twice
                    time.sleep(0.06)
                    first = self.reader.read_snapshot()
                    time.sleep(0.12)
                    snap = self.reader.read_snapshot()
                    if (first.prompt and first.prompt.signature) != (snap.prompt and snap.prompt.signature):
                        continue
                    psig = snap.prompt.signature if snap.prompt else ""
                    if wait_for_change and psig and psig == self._last_prompt_sig:
                        baseline_sig = sig
                        continue
                    self._last_fast_sig = sig
                    if psig:
                        self._last_prompt_sig = psig
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    text, _ = self.view.render(
                        snap, self.db, include_extra=include_extra, commit_seen=True
                    )
                    return self._text_result(f"[等待 {elapsed_ms}ms -> 捕获新时点]\n{text}")

        elapsed_ms = int((time.monotonic() - started) * 1000)
        snap = self.reader.read_snapshot()
        if snap.prompt:
            self._last_prompt_sig = snap.prompt.signature
        if last_sig:
            self._last_fast_sig = last_sig
        text, _ = self.view.render(snap, self.db, include_extra=include_extra, commit_seen=True)
        return self._text_result(f"[等待 {elapsed_ms}ms -> {reason}]\n{text}")

    def _tool_act(self, args: Dict[str, Any]) -> Dict[str, Any]:
        index = args.get("index")
        if index is not None:
            index = int(index)
        raw_indices = args.get("indices")
        indices = [int(x) for x in raw_indices] if isinstance(raw_indices, list) else None
        search_text = args.get("search_text")
        if search_text is not None:
            search_text = str(search_text).strip() or None
        cancel = bool(args.get("cancel", False))
        wait_next = bool(args.get("wait_next", True))
        timeout_sec = max(0.5, min(60.0, float(args.get("timeout_sec", 12.0))))
        include_extra = bool(args.get("include_extra", False))

        res = self.actuator.execute_with_followups(
            place=str(args.get("place") or "").strip() or None,
            position=str(args.get("position") or "").strip().lower() or None,
            index=index,
            indices=indices,
            cancel=cancel,
            wait_next=wait_next,
            timeout_sec=timeout_sec,
            search_text=search_text,
            expect_signature=self._last_prompt_sig,
        )
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.chosen_label:
            hdr += f" | 动作: {res.chosen_label}"
        if res.steps:
            hdr += f" | 步骤: {' -> '.join(res.steps)}"

        if res.snapshot is not None:
            snap = res.snapshot
            if snap.prompt:
                self._last_prompt_sig = snap.prompt.signature
            text, _ = self.view.render(snap, self.db, include_extra=include_extra, commit_seen=True)
            full = f"{hdr}\n{text}"
        else:
            full = hdr

        return self._text_result(full) if res.ok else self._error_result(full)

    def _tool_get_card(self, args: Dict[str, Any]) -> Dict[str, Any]:
        query = str(args.get("query", "")).strip()
        limit = max(1, min(20, int(args.get("limit", 5))))
        if not query:
            return self._error_result("query 不能为空")
        cards = self.db.search(query, limit=limit)
        if not cards:
            return self._text_result(f"未找到与 '{query}' 匹配的卡片。")
        chunks = [c.full_detail() for c in cards]
        return self._text_result("\n\n---\n\n".join(chunks))

    def handle_jsonrpc(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id and expect no response
        if req_id is None:
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion") or "2024-11-05"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "extra-hand", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}

        if method == "tools/call":
            tname = params.get("name", "")
            targs = params.get("arguments") or {}
            res = self.call_tool(tname, targs)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def run_stdio_server() -> None:
    """Run MCP server over stdin/stdout (newline-delimited JSON-RPC 2.0)."""
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    server = MasterDuelMCPServer()
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue

            resp = server.handle_jsonrpc(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        server.close()
