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
from .i18n import tr
from .launcher import close_game, launch_game
from .reader import MasterDuelReader
from . import sequence
from .ui_tree import format_ui_snapshot

TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "md_status",
        "description": (
            tr("tool.md_status")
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
            tr("tool.md_get_board")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_extra": {
                    "type": "boolean",
                    "description": tr("tool.md_get_board.include_extra"),
                    "default": False,
                },
                "reset_seen": {
                    "type": "boolean",
                    "description": tr("tool.md_get_board.reset_seen"),
                    "default": False,
                },
                "include_json": {
                    "type": "boolean",
                    "description": tr("tool.md_get_board.include_json"),
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_wait_timing",
        "description": (
            tr("tool.md_wait_timing")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_sec": {
                    "type": "number",
                    "description": tr("tool.md_wait_timing.timeout_sec"),
                    "default": 30,
                },
                "poll_ms": {
                    "type": "integer",
                    "description": tr("tool.md_wait_timing.poll_ms"),
                    "default": 150,
                },
                "wait_for_change": {
                    "type": "boolean",
                    "description": tr("tool.md_wait_timing.wait_for_change"),
                    "default": True,
                },
                "include_extra": {
                    "type": "boolean",
                    "description": tr("tool.md_wait_timing.include_extra"),
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_get_card",
        "description": (
            tr("tool.md_get_card")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": tr("tool.md_get_card.query"),
                },
                "limit": {
                    "type": "integer",
                    "description": tr("tool.md_get_card.limit"),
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
            tr("tool.md_act")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": tr("tool.md_act.index"),
                },
                "indices": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": tr("tool.md_act.indices"),
                },
                "search_text": {
                    "type": "string",
                    "description": tr("tool.md_act.search_text"),
                },
                "cancel": {
                    "type": "boolean",
                    "description": tr("tool.md_act.cancel"),
                    "default": False,
                },
                "place": {
                    "type": "string",
                    "description": tr("tool.md_act.place"),
                },
                "position": {
                    "type": "string",
                    "enum": ["atk", "def", "set"],
                    "description": tr("tool.md_act.position"),
                },
                "wait_next": {
                    "type": "boolean",
                    "description": tr("tool.md_act.wait_next"),
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": tr("tool.md_act.timeout_sec"),
                    "default": 12,
                },
                "include_extra": {
                    "type": "boolean",
                    "description": tr("tool.md_act.include_extra"),
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    sequence.TOOL,
    {
        "name": "md_set_chain_mode",
        "description": (
            tr("tool.md_set_chain_mode")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["auto", "on", "off"],
                    "description": tr("tool.md_set_chain_mode.mode"),
                }
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
    },
    {
        "name": "md_ui_state",
        "description": (
            tr("tool.md_ui_state")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_json": {
                    "type": "boolean",
                    "description": tr("tool.md_ui_state.include_json"),
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_ui_click",
        "description": (
            tr("tool.md_ui_click")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "index": {
                    "type": "integer",
                    "description": tr("tool.md_ui_click.index"),
                },
                "match": {
                    "type": "string",
                    "description": tr("tool.md_ui_click.match"),
                },
                "turn_order": {
                    "type": "string", "enum": ["first", "second"],
                    "description": tr("tool.md_ui_click.turn_order"),
                },
                "wait_change": {
                    "type": "boolean",
                    "description": tr("tool.md_ui_click.wait_change"),
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": tr("tool.md_ui_click.timeout_sec"),
                    "default": 10,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_surrender",
        "description": (
            tr("tool.md_surrender")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm": {"type": "boolean", "description": tr("tool.md_surrender.confirm"), "default": False},
                "wait_end": {
                    "type": "boolean",
                    "description": tr("tool.md_surrender.wait_end"),
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": tr("tool.md_surrender.timeout_sec"),
                    "default": 15,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_reset_seen",
        "description": tr("tool.md_reset_seen"),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "md_screenshot",
        "description": (
            tr("tool.md_screenshot")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["jpeg", "png"],
                    "description": tr("tool.md_screenshot.format"),
                    "default": "jpeg",
                },
                "quality": {
                    "type": "integer",
                    "description": tr("tool.md_screenshot.quality"),
                    "default": 82,
                },
                "max_width": {
                    "type": "integer",
                    "description": tr("tool.md_screenshot.max_width"),
                    "default": 1280,
                },
                "grid": {
                    "type": "boolean",
                    "description": tr("tool.md_screenshot.grid"),
                    "default": False,
                },
                "save_path": {
                    "type": "string",
                    "description": tr("tool.md_screenshot.save_path"),
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_custom_input",
        "description": (
            tr("tool.md_custom_input")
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
                    "description": tr("tool.md_custom_input.action"),
                },
                "x": {
                    "type": "number",
                    "description": tr("tool.md_custom_input.x"),
                },
                "y": {
                    "type": "number",
                    "description": tr("tool.md_custom_input.y"),
                },
                "x2": {
                    "type": "number",
                    "description": tr("tool.md_custom_input.x2"),
                },
                "y2": {
                    "type": "number",
                    "description": tr("tool.md_custom_input.y2"),
                },
                "coord_mode": {
                    "type": "string",
                    "enum": ["auto", "normalized", "client_px", "image_px", "unity_px"],
                    "description": tr("tool.md_custom_input.coord_mode"),
                    "default": "auto",
                },
                "ref_width": {
                    "type": "integer",
                    "description": tr("tool.md_custom_input.ref_width"),
                },
                "ref_height": {
                    "type": "integer",
                    "description": tr("tool.md_custom_input.ref_height"),
                },
                "delta": {
                    "type": "integer",
                    "description": tr("tool.md_custom_input.delta"),
                    "default": 0,
                },
                "steps": {
                    "type": "integer",
                    "description": tr("tool.md_custom_input.steps"),
                    "default": 1,
                },
                "key": {
                    "type": "string",
                    "description": tr("tool.md_custom_input.key"),
                },
                "text": {
                    "type": "string",
                    "description": tr("tool.md_custom_input.text"),
                },
                "hold_ms": {
                    "type": "integer",
                    "description": tr("tool.md_custom_input.hold_ms"),
                    "default": 50,
                },
                "post_wait_ms": {
                    "type": "integer",
                    "description": tr("tool.md_custom_input.post_wait_ms"),
                    "default": 350,
                },
                "include_ui": {
                    "type": "boolean",
                    "description": tr("tool.md_custom_input.include_ui"),
                    "default": True,
                },
                "include_screenshot": {
                    "type": "boolean",
                    "description": tr("tool.md_custom_input.include_screenshot"),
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
            tr("tool.md_launch_game")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "wait_ready": {
                    "type": "boolean",
                    "description": tr("tool.md_launch_game.wait_ready"),
                    "default": True,
                },
                "skip_title": {
                    "type": "boolean",
                    "description": tr("tool.md_launch_game.skip_title"),
                    "default": True,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": tr("tool.md_launch_game.timeout_sec"),
                    "default": 90,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_close_game",
        "description": (
            tr("tool.md_close_game")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "force": {
                    "type": "boolean",
                    "description": tr("tool.md_close_game.force"),
                    "default": False,
                },
                "timeout_sec": {
                    "type": "number",
                    "description": tr("tool.md_close_game.timeout_sec"),
                    "default": 10,
                },
                "fallback_force": {
                    "type": "boolean",
                    "description": tr("tool.md_close_game.fallback_force"),
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_list",
        "description": (
            tr("tool.md_deck_list")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_json": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_list.include_json"),
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_detail",
        "description": (
            tr("tool.md_deck_detail")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "deck": {
                    "type": "string",
                    "description": tr("tool.md_deck_detail.deck"),
                },
                "include_json": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_detail.include_json"),
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_card_inventory",
        "description": (
            tr("tool.md_card_inventory")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": tr("tool.md_card_inventory.query"),
                    "default": "",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": tr("tool.md_card_inventory.queries"),
                },
                "rarity": {
                    "type": "string",
                    "enum": ["N", "R", "SR", "UR"],
                    "description": tr("tool.md_card_inventory.rarity"),
                },
                "owned_only": {
                    "type": "boolean",
                    "description": tr("tool.md_card_inventory.owned_only"),
                    "default": True,
                },
                "dismantleable_only": {
                    "type": "boolean",
                    "description": tr("tool.md_card_inventory.dismantleable_only"),
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": tr("tool.md_card_inventory.limit"),
                    "default": 30,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_edit_state",
        "description": (
            tr("tool.md_deck_edit_state")
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_json": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_edit_state.include_json"),
                    "default": False,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "md_deck_edit_act",
        "description": (
            tr("tool.md_deck_edit_act")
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
                    "description": tr("tool.md_deck_edit_act.action"),
                },
                "deck": {
                    "type": "string",
                    "description": tr("tool.md_deck_edit_act.deck"),
                },
                "name": {
                    "type": "string",
                    "description": tr("tool.md_deck_edit_act.name"),
                },
                "card": {
                    "type": "string",
                    "description": tr("tool.md_deck_edit_act.card"),
                },
                "cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": tr("tool.md_deck_edit_act.cards"),
                },
                "ydk": {
                    "type": "string",
                    "description": tr("tool.md_deck_edit_act.ydk"),
                },
                "query": {
                    "type": "string",
                    "description": tr("tool.md_deck_edit_act.query"),
                },
                "count": {
                    "type": "integer",
                    "description": tr("tool.md_deck_edit_act.count"),
                    "default": 1,
                },
                "show_unowned": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_edit_act.show_unowned"),
                },
                "allow_unowned": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_edit_act.allow_unowned"),
                    "default": True,
                },
                "confirm": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_edit_act.confirm"),
                    "default": False,
                },
                "discard": {
                    "type": "boolean",
                    "description": tr("tool.md_deck_edit_act.discard"),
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
            if name == "md_sequence":
                return self._tool_sequence(args)
            if name == "md_act":
                return self._tool_act(args)
            if name == "md_set_chain_mode":
                res = self.actuator.set_chain_mode(str(args.get("mode", "")))
                msg = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
                if res.steps:
                    msg += tr("server.steps", items=' -> '.join(res.steps))
                return self._text_result(msg) if res.ok else self._error_result(msg)
            if name == "md_ui_state":
                return self._tool_ui_state(args)
            if name == "md_ui_click":
                return self._tool_ui_click(args)
            if name == "md_surrender":
                return self._tool_surrender(args)
            if name == "md_reset_seen":
                self.view.reset()
                return self._text_result(tr("server.seen_reset"))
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
            return self._error_result(tr("server.unknown_tool", name=name))
        except Exception as exc:
            return self._error_result(tr("server.tool_exception", name=name, exc=exc))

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
            return self._error_result(tr("server.shot_failed", error=shot.error))

        top_view = ""
        try:
            ui = self.actuator.read_ui()
            if ui.connected:
                top_view = tr("server.shot_view", top_view=ui.top_view)
        except Exception:
            pass
        saved_note = tr("server.shot_saved", saved_path=shot.saved_path) if shot.saved_path else ""
        grid_note = tr("server.shot_grid") if grid else ""
        caption = (
            tr(
                "server.shot_info",
                mime_type=shot.mime_type,
                raw_bytes_count=len(shot.raw_bytes) // 1024,
                method=shot.method,
                client_width=shot.client_width,
                client_height=shot.client_height,
                image_width=shot.image_width,
                image_height=shot.image_height,
                top_view=top_view,
                grid_note=grid_note,
                saved_note=saved_note,
            )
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
            hdr += tr("server.steps", items=' -> '.join(res.steps))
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
                tr(
                    "server.launch_info",
                    pid=res.pid,
                    top_view=res.top_view or tr('common.loading'),
                    elapsed_sec=res.elapsed_sec,
                )
            )
        if res.steps:
            lines.append(tr("server.steps_line") + " -> ".join(res.steps))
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
        force = args.get("force") is True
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
            lines.append(tr("server.steps_line") + " -> ".join(res.steps))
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
        for key in ("confirm", "discard"):
            if key in args and type(args[key]) is not bool:
                return self._error_result(tr("server.bool_only", key=key))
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
            confirm=args.get("confirm") is True,
            discard=args.get("discard") is True,
            name=str(args["name"]) if args.get("name") is not None else None,
            cards=cards_list,
            ydk=str(args["ydk"]) if args.get("ydk") is not None else None,
        )
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += tr("server.steps", items=' -> '.join(res.steps))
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
            index=index, match=match, wait_change=wait_change, timeout_sec=timeout_sec,
            turn_order=args.get("turn_order"),
        )
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += tr("server.steps", items=' -> '.join(res.steps))
        if res.ui_snapshot is not None:
            full = f"{hdr}\n{format_ui_snapshot(res.ui_snapshot)}"
        else:
            full = hdr
        return self._text_result(full) if res.ok else self._error_result(full)

    def _tool_surrender(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if args.get("confirm") is not True:
            return self._error_result(tr("surrender.needs_consent"))
        wait_end = bool(args.get("wait_end", True))
        timeout_sec = max(1.0, min(45.0, float(args.get("timeout_sec", 15.0))))
        res = self.actuator.surrender(wait_end=wait_end, timeout_sec=timeout_sec)
        hdr = f"[{'OK' if res.ok else 'FAIL'}] {res.message}"
        if res.steps:
            hdr += tr("server.steps", items=' -> '.join(res.steps))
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
            tag = tr("common.duel_over") if baseline_fast.get("duel_over") else tr("server.pending")
            return self._text_result(tr("server.wait", elapsed_ms=elapsed_ms, tag=tag, text=text))

        reason = tr("common.timeout")
        duel_over_since: Optional[float] = None
        last_sig = baseline_sig
        while time.monotonic() < deadline:
            time.sleep(poll_sec)
            fast = self.reader.read_fast_timing()
            sig = str(fast.get("signature") or "")
            if sig:
                last_sig = sig
            if not fast.get("connected"):
                reason = tr("server.disconnected", error=fast.get('error', ''))
                break
            if not fast.get("in_duel"):
                if baseline_fast.get("in_duel") or duel_over_since is not None:
                    reason = tr("server.left_duel")
                    break
                continue
            if fast.get("duel_over"):
                if fast.get("duel_end_ready", False):
                    reason = tr("server.duel_over_ready")
                    break
                if duel_over_since is None:
                    duel_over_since = time.monotonic()
                if time.monotonic() - duel_over_since >= 8.0:
                    reason = tr("common.duel_over")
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
                    return self._text_result(tr("server.wait_new", elapsed_ms=elapsed_ms, text=text))

        elapsed_ms = int((time.monotonic() - started) * 1000)
        snap = self.reader.read_snapshot()
        if snap.prompt:
            self._last_prompt_sig = snap.prompt.signature
        if last_sig:
            self._last_fast_sig = last_sig
        text, _ = self.view.render(snap, self.db, include_extra=include_extra, commit_seen=True)
        return self._text_result(tr("server.wait", elapsed_ms=elapsed_ms, tag=reason, text=text))

    def _tool_sequence(self, args, guard=None):
        ok, text, snap = sequence.run(self.actuator, args, self._last_prompt_sig, guard)
        if snap is not None:
            self._last_prompt_sig = snap.prompt.signature if snap.prompt else ""
            board, _ = self.view.render(snap, self.db, include_extra=args.get("include_extra", False), commit_seen=True)
            text += "\n" + board
        return self._text_result(text) if ok else self._error_result(text)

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
            hdr += tr("server.action", chosen_label=res.chosen_label)
        if res.steps:
            hdr += tr("server.steps", items=' -> '.join(res.steps))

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
            return self._error_result(tr("server.query_empty"))
        cards = self.db.search(query, limit=limit)
        if not cards:
            return self._text_result(tr("server.card_not_found", query=query))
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
