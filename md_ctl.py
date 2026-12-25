#!/usr/bin/env python3
"""CLI controller & live inspector for Yu-Gi-Oh! Master Duel (read-only)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from md_mcp.actuator import MasterDuelActuator
from md_mcp.carddb import CardDB
from md_mcp.compact_view import CompactViewManager
from md_mcp.deck import (
    DeckManager,
    format_account_summary,
    format_card_check,
    format_deck_detail,
    format_editor_state,
    format_inventory_search,
)
from md_mcp.i18n import tr
from md_mcp.il2cpp import (
    OwnedContext,
    OwnedRef,
    discover_class_table_rva,
    find_masterduel_pid,
    to_local_path,
)
from md_mcp.constants import SUPPORTED_LAYOUTS
from md_mcp.launcher import close_game, launch_game
from md_mcp.reader import MasterDuelReader
from md_mcp.server import MasterDuelMCPServer, run_stdio_server
from md_mcp.sequence import request_stop
from md_mcp.ui_tree import format_ui_snapshot


def _dump_ref(ref: Any, max_fields: int = 35) -> Any:
    if not isinstance(ref, OwnedRef):
        return ref
    out: Dict[str, Any] = {"__class__": ref.class_name()}
    for fn in ref.field_names()[:max_fields]:
        v = ref.try_get(fn, "<err>")
        if isinstance(v, OwnedRef):
            cn = v.class_name()
            if "[" in cn:
                arr = v.as_array(12)
                out[fn] = [x.class_name() if isinstance(x, OwnedRef) else x for x in arr]
            elif "Dictionary" in cn:
                d = v.as_dict(20)
                out[fn] = {str(k): (val.class_name() if isinstance(val, OwnedRef) else val) for k, val in d.items()}
            elif "List" in cn:
                out[fn] = f"<List size={v.try_get('_size', '?')}>"
            else:
                out[fn] = f"<{cn}>"
        else:
            out[fn] = v
    return out


def cmd_inspect(reader: MasterDuelReader, args: argparse.Namespace) -> int:
    """Deep raw dump of dialogs, lists, selection UI, chain, and log for debugging."""
    ok, err = reader.ensure_connected(args.pid)
    if not ok or reader._ctx is None:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    ctx = reader._ctx
    ctx.begin_snapshot()
    dc = ctx.get_class("YgomGame.Duel.DuelClient").try_get("instance")
    if not isinstance(dc, OwnedRef):
        print("Not in duel (DuelClient.instance is null).")
        return 0
    w = dc.try_get("effectWorker")
    hud = dc.try_get("duelHUD")
    eng = ctx.get_class("YgomGame.Duel.Engine").try_get("s_instance")
    work, wmode = reader._get_engine_work(eng)

    dump: Dict[str, Any] = {
        "work_mode": wmode,
        "isOnlineMode": eng.try_get("isOnlineMode") if isinstance(eng, OwnedRef) else None,
        "worker": {
            "inputting": w.try_get("inputting"),
            "inputAvailable": w.try_get("inputAvailable"),
            "currentActType": w.try_get("currentActType"),
            "currentViewType": w.try_get("currentViewType"),
            "prevViewType": w.try_get("prevViewType"),
            "prevViewParam1": w.try_get("prevViewParam1"),
            "prevViewParam2": w.try_get("prevViewParam2"),
            "prevViewParam3": w.try_get("prevViewParam3"),
            "dlgTextId": w.try_get("dlgTextId"),
            "lastDialogTextId": w.try_get("lastDialogTextId"),
        },
        "commandOperation": _dump_ref(w.try_get("commandOperation")),
        "selectStandOperation": _dump_ref(w.try_get("selectStandOperation")),
        "chainManager": _dump_ref(w.try_get("chainManager")),
        "cardSelectionList": _dump_ref(hud.try_get("cardSelectionList")) if isinstance(hud, OwnedRef) else None,
        "dialogs": {
            dn: _dump_ref(w.try_get(dn), 18)
            for dn in ("okDialog", "confirmDialog", "selectDialog", "pullDownDialog", "diceDialog", "coinDialog", "ritualDialog")
        },
    }
    if isinstance(work, OwnedRef):
        dump["currentDialogData"] = _dump_ref(work.try_get("currentDialogData"))
        dump["currentListData"] = _dump_ref(work.try_get("currentListData"))
        ed = work.try_get("currentEngineData")
        if isinstance(ed, OwnedRef):
            pm = ed.try_get("posMask")
            dump["posMask"] = pm.as_dict(50) if isinstance(pm, OwnedRef) else None
    if isinstance(hud, OwnedRef):
        log = hud.try_get("duellog")
        if isinstance(log, OwnedRef):
            dump["duellog_fields"] = log.field_names()
            bl = log.try_get("m_LogBaseItemList")
            if isinstance(bl, OwnedRef):
                items = bl.as_list(5000)
                dump["duellog_tail"] = [_dump_ref(x, 10) for x in items[-6:]]
    print(json.dumps(dump, ensure_ascii=False, indent=2, default=str))
    return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Yu-Gi-Oh! Master Duel Read-Only CLI / MCP")
    parser.add_argument("--pid", type=int, default=None, help="Specify masterduel.exe PID manually")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show Master Duel process and duel status")

    p_board = sub.add_parser("board", help="Show compact duel board & legal actions")
    p_board.add_argument("--extra", action="store_true", help="Include my Extra Deck list")
    p_board.add_argument("--json", action="store_true", help="Output structured JSON")

    p_wait = sub.add_parser("wait", help="Wait for next actionable timing/prompt")
    p_wait.add_argument("--timeout", type=float, default=30.0, help="Timeout in seconds")
    p_wait.add_argument("--poll-ms", type=int, default=150, help="Poll interval in ms")
    p_wait.add_argument("--immediate", action="store_true", help="Return immediately if already actionable")
    p_wait.add_argument("--extra", action="store_true", help="Include my Extra Deck list")

    p_card = sub.add_parser("card", help="Look up card info by cid / password / keyword")
    p_card.add_argument("query", help="MD cid, YGOPro password, or card name keyword")
    p_card.add_argument("--limit", type=int, default=5)

    plan = sub.add_parser("sequence", help=tr("sequence.cli"))
    plan.add_argument("file", type=Path, help=tr("sequence.file"))
    sub.add_parser("stop-sequence", help=tr("sequence.stop_help"))

    p_act = sub.add_parser("act", help="Execute a legal action by option index (external Win32 click)")
    p_act.add_argument("target", nargs="?", default=None, help="Option index (e.g. '3'), comma list ('0,2'), or '[]' for min_select=0")
    p_act.add_argument("--search-text", default=None, help="Card name search text for CardDeclare selection list")
    p_act.add_argument("--place", default=None, help=tr("cli.help_place"))
    p_act.add_argument("--position", default=None, choices=["atk", "def", "set"], help="Pre-chosen battle position for the same card")
    p_act.add_argument("--cancel", action="store_true", help="Cancel / pass current prompt")
    p_act.add_argument("--no-wait", action="store_true", help="Do not wait for next prompt")
    p_act.add_argument("--timeout", type=float, default=12.0, help="Wait timeout in seconds")
    p_act.add_argument("--extra", action="store_true", help="Include my Extra Deck list in returned board")

    p_cm = sub.add_parser("chain-mode", help="Set duel chain confirmation toggle (auto / on / off)")
    p_cm.add_argument("mode", choices=["auto", "on", "off"], help="Target chain toggle mode")

    p_ui = sub.add_parser("ui", help="Show zero-OCR Unity UI state (lobby, Solo, dialogs, ResultView)")
    p_ui.add_argument("--json", action="store_true", help="Output structured JSON")

    p_uic = sub.add_parser("ui-click", help="Click an active UI button by index or text match")
    p_uic.add_argument("target", help=tr("cli.help_ui_click"))
    p_uic.add_argument("--turn-order", choices=["first", "second"], help="Choose turn order once when queuing for a standard duel")
    p_uic.add_argument("--no-wait", action="store_true", help="Do not wait for screen transition")
    p_uic.add_argument("--timeout", type=float, default=10.0, help="Transition wait timeout in seconds")

    p_sur = sub.add_parser("surrender", help="Safely surrender current duel (menu -> surrender -> confirm)")
    p_sur.add_argument("--confirm", action="store_true", help="Player has confirmed surrender for this duel")
    p_sur.add_argument("--no-wait", action="store_true", help="Do not wait for duel end screen")
    p_sur.add_argument("--timeout", type=float, default=15.0, help="Wait timeout in seconds")

    p_shot = sub.add_parser("screenshot", help="Capture Master Duel window screenshot to file")
    p_shot.add_argument("-o", "--out", required=True, help="Output image path (.jpg or .png)")
    p_shot.add_argument("--format", choices=["jpeg", "png"], default=None, help="Image format (inferred from extension if omitted)")
    p_shot.add_argument("--quality", type=int, default=82, help="JPEG quality (40-95)")
    p_shot.add_argument("--max-width", type=int, default=1280, help="Max width (0 for original)")
    p_shot.add_argument("--grid", action="store_true", help="Overlay normalized 0.1..0.9 coordinate grid")

    p_inp = sub.add_parser("input", help="Send custom mouse/keyboard input to Master Duel window")
    p_inp.add_argument(
        "action",
        choices=["click", "right_click", "double_click", "move", "drag", "scroll", "key", "type_text"],
        help="Input action type",
    )
    p_inp.add_argument("--x", type=float, default=None)
    p_inp.add_argument("--y", type=float, default=None)
    p_inp.add_argument("--x2", type=float, default=None)
    p_inp.add_argument("--y2", type=float, default=None)
    p_inp.add_argument("--coord-mode", choices=["auto", "normalized", "client_px", "image_px", "unity_px"], default="auto")
    p_inp.add_argument("--delta", type=int, default=0, help="Scroll notches (+up / -down)")
    p_inp.add_argument("--steps", type=int, default=1, help="Scroll repeat steps")
    p_inp.add_argument("--key", type=str, default=None, help="Key or combo (e.g. ESC, ENTER, CTRL+A)")
    p_inp.add_argument("--text", type=str, default=None, help="Unicode text for type_text")
    p_inp.add_argument("--hold-ms", type=int, default=50)
    p_inp.add_argument("--wait-ms", type=int, default=350)

    p_launch = sub.add_parser("launch", help="Launch Master Duel via Steam and wait for readiness")
    p_launch.add_argument("--no-wait", action="store_true", help="Do not wait for window/Unity readiness")
    p_launch.add_argument("--no-skip-title", action="store_true", help="Do not auto-click past Title screen")
    p_launch.add_argument("--timeout", type=float, default=90.0)

    p_close = sub.add_parser("close", help="Close Master Duel cleanly (WM_CLOSE with optional force)")
    p_close.add_argument("--force", action="store_true", help="Force-terminate immediately")
    p_close.add_argument("--no-fallback-force", action="store_true", help="Do not force-kill if WM_CLOSE times out")
    p_close.add_argument("--timeout", type=float, default=10.0)

    p_dlist = sub.add_parser("decks", help="List all account decks, gems, CP, and owned card count")
    p_dlist.add_argument("--json", action="store_true")

    p_ddet = sub.add_parser("deck", help="Show full card list and live banlist audit for a deck")
    p_ddet.add_argument("query", nargs="?", default=None, help="Deck ID or name (defaults to edited or main deck)")
    p_ddet.add_argument("--json", action="store_true")

    p_inv = sub.add_parser("inventory", help="Search owned/all card collection or batch-check cards")
    p_inv.add_argument("query", nargs="?", default="", help="Keyword / cid / password")
    p_inv.add_argument("--check", nargs="+", default=None, help="Batch-check list of card names/cids")
    p_inv.add_argument("--rarity", choices=["N", "R", "SR", "UR"], default=None)
    p_inv.add_argument("--all", action="store_true", help="Include unowned cards")
    p_inv.add_argument("--dismantleable", action="store_true", help="Only dismantleable cards")
    p_inv.add_argument("--limit", type=int, default=30)

    p_dest = sub.add_parser("deck-state", help="Show live DeckEditViewController2 state")
    p_dest.add_argument("--json", action="store_true")

    p_dact = sub.add_parser("deck-act", help="Execute live deck management / editor action")
    p_dact.add_argument(
        "action",
        choices=[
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
    )
    p_dact.add_argument("--deck", default=None)
    p_dact.add_argument("--name", default=None)
    p_dact.add_argument("--card", default=None)
    p_dact.add_argument("--cards", nargs="+", default=None, help="Target cards for sync_deck")
    p_dact.add_argument("--ydk-file", default=None, help="Path to a .ydk file for sync_deck")
    p_dact.add_argument("--query", default=None)
    p_dact.add_argument("--count", type=int, default=1)
    p_dact.add_argument("--show-unowned", choices=["on", "off"], default=None)
    p_dact.add_argument("--confirm", action="store_true")
    p_dact.add_argument("--discard", action="store_true")

    sub.add_parser("inspect", help="Dump raw dialog/list/selection/chain/log structures")
    sub.add_parser("scan-rva", help="Force-scan GameAssembly.dll for IL2CPP class table RVA (update-resilience check)")
    sub.add_parser("serve", help="Run stdio MCP server")

    args = parser.parse_args()
    if args.cmd == "surrender" and not args.confirm:
        parser.error("Surrender requires player confirmation and --confirm")

    if args.cmd == "stop-sequence":
        request_stop()
        print(tr("sequence.stop_requested"))
        return 0

    if args.cmd == "sequence":
        if args.pid is not None:
            parser.error(tr("sequence.no_pid"))
        try:
            payload = json.loads(args.file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        server = MasterDuelMCPServer()
        try:
            result = server.call_tool("md_sequence", payload)
            print(result["content"][0]["text"])
            return int(result["isError"])
        finally:
            server.close()

    if args.cmd == "serve":
        run_stdio_server()
        return 0

    db = CardDB()
    reader = MasterDuelReader(carddb=db)
    view = CompactViewManager()
    try:
        if args.cmd == "card":
            cards = db.search(args.query, limit=args.limit)
            if not cards:
                print(tr("cli.card_not_found", query=args.query))
                return 1
            print("\n\n---\n\n".join(c.full_detail() for c in cards))
            return 0

        if args.cmd == "status":
            t0 = time.monotonic()
            snap = reader.read_snapshot(pid=args.pid)
            ms = int((time.monotonic() - t0) * 1000)
            ctx = reader._ctx
            print(
                json.dumps(
                    {
                        "connected": snap.connected,
                        "pid": snap.pid,
                        "class_table_rva": hex(ctx.rva) if ctx is not None else None,
                        "rva_source": ctx.rva_source if ctx is not None else None,
                        "in_duel": snap.in_duel,
                        "work_mode": snap.work_mode,
                        "is_online": snap.is_online,
                        "view_stack": [v.split(".")[-1] for v in snap.view_stack[-5:]],
                        "turn": snap.turn,
                        "phase": snap.phase_name,
                        "needs_action": snap.needs_action,
                        "act_type": snap.current_act_type_name,
                        "prompt_kind": snap.prompt.kind if snap.prompt else None,
                        "read_ms": ms,
                        "error": snap.error or None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if snap.connected else 1

        if args.cmd == "board":
            snap = reader.read_snapshot(pid=args.pid)
            if args.json:
                print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
            else:
                text, _ = view.render(snap, db, include_extra=args.extra, commit_seen=False)
                print(text)
            return 0 if snap.connected else 1

        if args.cmd == "wait":
            started = time.monotonic()
            deadline = started + args.timeout
            poll_sec = max(0.05, args.poll_ms / 1000.0)
            base = reader.read_fast_timing(pid=args.pid)
            base_sig = str(base.get("signature") or "")
            if args.immediate and (base.get("needs_action") or base.get("duel_over")):
                if base.get("duel_over") and not base.get("duel_end_ready", False):
                    duel_over_dl = min(deadline, time.monotonic() + 8.0)
                    while time.monotonic() < duel_over_dl:
                        time.sleep(poll_sec)
                        fast = reader.read_fast_timing(pid=args.pid)
                        if not fast.get("connected") or not fast.get("in_duel") or fast.get("duel_end_ready", False):
                            break
                snap = reader.read_snapshot(pid=args.pid)
                text, _ = view.render(snap, db, include_extra=args.extra, commit_seen=False)
                print(tr("cli.wait_pending", monotonic=int((time.monotonic() - started)*1000), text=text))
                return 0
            duel_over_since = None
            while time.monotonic() < deadline:
                time.sleep(poll_sec)
                fast = reader.read_fast_timing(pid=args.pid)
                sig = str(fast.get("signature") or "")
                if not fast.get("connected"):
                    print(tr("cli.interrupted", error=fast.get('error')))
                    return 1
                if not fast.get("in_duel"):
                    if base.get("in_duel") or duel_over_since is not None:
                        break
                    continue
                if fast.get("duel_over"):
                    if fast.get("duel_end_ready", False):
                        break
                    if duel_over_since is None:
                        duel_over_since = time.monotonic()
                    if time.monotonic() - duel_over_since >= 8.0:
                        break
                    continue
                if fast.get("needs_action") and (args.immediate or sig != base_sig):
                    time.sleep(0.06)
                    snap = reader.read_snapshot(pid=args.pid)
                    text, _ = view.render(snap, db, include_extra=args.extra, commit_seen=False)
                    print(tr("cli.wait_new", monotonic=int((time.monotonic() - started)*1000), text=text))
                    return 0
            snap = reader.read_snapshot(pid=args.pid)
            text, _ = view.render(snap, db, include_extra=args.extra, commit_seen=False)
            print(tr(
                "cli.wait_ended",
                monotonic=int((time.monotonic() - started)*1000),
                duel_over_since=tr('common.duel_over') if duel_over_since is not None else tr('common.timeout'),
                text=text,
            ))
            return 0

        if args.cmd == "act":
            actuator = MasterDuelActuator(reader)
            idx = None
            idxs = None
            if args.target is not None:
                raw_t = args.target.strip()
                if raw_t == "[]":
                    idxs = []
                else:
                    parts = [p.strip() for p in raw_t.split(",") if p.strip()]
                    if len(parts) == 1:
                        idx = int(parts[0])
                    elif len(parts) > 1:
                        idxs = [int(p) for p in parts]
            search_text = args.search_text.strip() if isinstance(args.search_text, str) and args.search_text.strip() else None
            res = actuator.execute_with_followups(
                place=args.place,
                position=args.position,
                index=idx,
                indices=idxs,
                cancel=args.cancel,
                wait_next=not args.no_wait,
                timeout_sec=args.timeout,
                search_text=search_text,
            )
            print(tr("cli.result", ok='OK' if res.ok else 'FAIL', message=res.message, chosen_label=res.chosen_label))
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            if res.snapshot is not None:
                text, _ = view.render(res.snapshot, db, include_extra=args.extra, commit_seen=False)
                print(text)
            return 0 if res.ok else 1

        if args.cmd == "chain-mode":
            actuator = MasterDuelActuator(reader)
            res = actuator.set_chain_mode(args.mode)
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            return 0 if res.ok else 1

        if args.cmd == "ui":
            actuator = MasterDuelActuator(reader)
            ui = actuator.read_ui()
            if args.json:
                print(json.dumps(ui.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_ui_snapshot(ui))
            return 0 if ui.connected else 1

        if args.cmd == "ui-click":
            actuator = MasterDuelActuator(reader)
            idx = None
            match = None
            if args.target.isdigit():
                idx = int(args.target)
            else:
                match = args.target
            res = actuator.click_ui(
                turn_order=args.turn_order,
                index=idx,
                match=match,
                wait_change=not args.no_wait,
                timeout_sec=args.timeout,
            )
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            if res.ui_snapshot is not None:
                print(format_ui_snapshot(res.ui_snapshot))
            return 0 if res.ok else 1

        if args.cmd == "surrender":
            actuator = MasterDuelActuator(reader)
            res = actuator.surrender(wait_end=not args.no_wait, timeout_sec=args.timeout)
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            if res.snapshot is not None:
                text, _ = view.render(res.snapshot, db, include_extra=False, commit_seen=False)
                print(text)
            return 0 if res.ok else 1

        if args.cmd == "screenshot":
            actuator = MasterDuelActuator(reader)
            fmt = args.format
            if fmt is None:
                fmt = "png" if str(args.out).lower().endswith(".png") else "jpeg"
            shot = actuator.screenshot(
                fmt=fmt,
                quality=args.quality,
                max_width=args.max_width,
                grid=args.grid,
                save_path=args.out,
            )
            if not shot.ok:
                print(f"[FAIL] {shot.error}", file=sys.stderr)
                return 1
            print(
                f"[OK] Saved {shot.saved_path} ({shot.mime_type}, {len(shot.raw_bytes)} B, "
                f"client={shot.client_width}x{shot.client_height}, img={shot.image_width}x{shot.image_height}, {shot.method})"
            )
            return 0

        if args.cmd == "input":
            actuator = MasterDuelActuator(reader)
            res = actuator.custom_input(
                action=args.action,
                x=args.x,
                y=args.y,
                x2=args.x2,
                y2=args.y2,
                coord_mode=args.coord_mode,
                delta=args.delta,
                steps=args.steps,
                key=args.key,
                text=args.text,
                hold_ms=args.hold_ms,
                post_wait_ms=args.wait_ms,
            )
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            return 0 if res.ok else 1

        if args.cmd == "launch":
            actuator = MasterDuelActuator(reader)
            res = launch_game(
                reader=reader,
                actuator=actuator,
                wait_ready=not args.no_wait,
                skip_title=not args.no_skip_title,
                timeout_sec=args.timeout,
            )
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.pid:
                print(tr(
                    "cli.launch_info",
                    pid=res.pid,
                    top_view=res.top_view or tr('common.loading'),
                    elapsed_sec=res.elapsed_sec,
                ))
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            return 0 if res.ok else 1

        if args.cmd == "close":
            res = close_game(
                reader=reader,
                force=args.force,
                timeout_sec=args.timeout,
                fallback_force=not args.no_fallback_force,
            )
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            return 0 if res.ok else 1

        if args.cmd == "decks":
            dm = DeckManager(reader, MasterDuelActuator(reader), db)
            summary = dm.get_account_summary(pid=args.pid)
            if args.json:
                print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_account_summary(summary))
            return 0 if summary.connected else 1

        if args.cmd == "deck":
            dm = DeckManager(reader, MasterDuelActuator(reader), db)
            det = dm.get_deck_detail(deck_query=args.query, pid=args.pid)
            if args.json:
                print(json.dumps(det.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_deck_detail(det))
            return 0 if det.ok else 1

        if args.cmd == "inventory":
            dm = DeckManager(reader, MasterDuelActuator(reader), db)
            if args.check:
                items = dm.check_cards(args.check, pid=args.pid)
                print(format_card_check(items))
                return 0
            res = dm.search_inventory(
                query=args.query,
                rarity=args.rarity,
                owned_only=not args.all,
                dismantleable_only=args.dismantleable,
                limit=args.limit,
                pid=args.pid,
            )
            print(format_inventory_search(res))
            return 0 if res.ok else 1

        if args.cmd == "deck-state":
            dm = DeckManager(reader, MasterDuelActuator(reader), db)
            st = dm.get_editor_state(pid=args.pid)
            if args.json:
                print(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(format_editor_state(st))
            return 0 if st.ok else 1

        if args.cmd == "deck-act":
            dm = DeckManager(reader, MasterDuelActuator(reader), db)
            su = None
            if args.show_unowned == "on":
                su = True
            elif args.show_unowned == "off":
                su = False
            ydk_text = None
            if args.ydk_file:
                ydk_text = Path(args.ydk_file).read_text(encoding="utf-8", errors="ignore")
            res = dm.edit_action(
                action=args.action,
                deck_query=args.deck,
                query=args.query,
                card=args.card,
                count=args.count,
                show_unowned=su,
                confirm=args.confirm,
                discard=args.discard,
                name=args.name,
                cards=args.cards,
                ydk=ydk_text,
            )
            print(f"[{'OK' if res.ok else 'FAIL'}] {res.message}")
            if res.steps:
                print(tr("cli.steps", items=' -> '.join(res.steps)))
            if res.editor_state is not None and res.editor_state.in_editor:
                print(format_editor_state(res.editor_state))
            return 0 if res.ok else 1

        if args.cmd == "inspect":
            return cmd_inspect(reader, args)

        if args.cmd == "scan-rva":
            target_pid = args.pid or find_masterduel_pid()
            if not target_pid:
                print(tr("cli.no_process"), file=sys.stderr)
                return 1
            mem, ctx = OwnedContext.connect(target_pid, force_scan=True)
            try:
                mods = mem.modules()
                ga = next(m for m in mods if m["name"].lower() == "gameassembly.dll")
                rva, tptr, stats = discover_class_table_rva(
                    mem,
                    ga_base=int(ga["address"]),
                    ga_size=int(ga.get("size", 0) or 0),
                    ga_path=to_local_path(ga["path"]),
                    meta=ctx.metadata,
                )
                builtin = SUPPORTED_LAYOUTS.get(ctx.game_assembly_sha256)
                report = {
                    "pid": target_pid,
                    "game_assembly_sha256": ctx.game_assembly_sha256,
                    "metadata_version": ctx.metadata.version,
                    "type_count": ctx.metadata.type_count,
                    "builtin_rva": hex(builtin) if builtin is not None else None,
                    "matches_builtin": (builtin == rva) if builtin is not None else None,
                    **stats,
                }
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0
            finally:
                mem.close()

        return 0
    finally:
        reader.close()
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
