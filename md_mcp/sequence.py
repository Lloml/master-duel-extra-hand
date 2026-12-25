"""Bounded, opt-in duel plans. A plan never carries a menu index between reads."""
from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .actuator import MasterDuelActuator
from .i18n import tr
from .state import DuelSnapshot

_ACTIONS = {
    "IDLE": ("action", "summon", "summonsp", "set", "setmonst", "reverse", "turnatk", "turndef"),
    "BATTLE": ("attack", "action"),
    "SELECT_LIST": ("select", "skip"),
    "SELECT_TARGET": ("target",),
    "SELECT_PLACE": ("place",),
    "SELECT_STAND": ("position",),
    "DIALOG": ("yes", "no"),
}
_ID = {"type": "integer", "minimum": 1}
_STEP = {
    "kind": {"enum": list(_ACTIONS)},
    "action": {"enum": sorted({a for actions in _ACTIONS.values() for a in actions})},
    "chain": {"type": "array", "items": _ID, "maxItems": 30, "description": tr("sequence.chain")},
    "cid": _ID, "uid": _ID, "trigger_cid": _ID,
    "pos_id": {"type": "integer", "minimum": 0, "maximum": 17},
    "is_mine": {"type": "boolean"},
    "count": _ID, "cancelable": {"type": "boolean"},
    "client_text": {"type": "string", "minLength": 1, "description": tr("sequence.client_text")},
    "any_deck_copy": {"type": "boolean", "description": tr("sequence.copy")},
    "cmd_val": {"type": "integer", "minimum": 0},
}
_FIELDS = {
    "steps": {"type": "array", "minItems": 1, "maxItems": 16,
              "items": {"type": "object", "properties": _STEP, "additionalProperties": False,
                        "required": ["kind", "action", "chain"]}},
    "timeout_sec": {"type": "number", "minimum": 0.5, "maximum": 12, "default": 4},
    "min_time_left": {"type": "integer", "minimum": 0, "default": 0},
    "include_extra": {"type": "boolean"},
}
TOOL = {"name": "md_sequence", "description": tr("sequence.help"),
        "inputSchema": {"type": "object", "properties": _FIELDS,
                        "required": ["steps"], "additionalProperties": False}}


def _valid(value, spec):
    if "enum" in spec:
        return value in spec["enum"]
    kind = spec["type"]
    if kind == "object":
        return (isinstance(value, dict) and all(k in value for k in spec["required"])
                and all(k in spec["properties"] and _valid(v, spec["properties"][k]) for k, v in value.items()))
    if kind == "array":
        return (isinstance(value, list) and spec.get("minItems", 0) <= len(value) <= spec["maxItems"]
                and all(_valid(v, spec["items"]) for v in value))
    if kind == "string":
        return isinstance(value, str) and bool(value.strip())
    if kind == "boolean":
        return type(value) is bool
    return (type(value) in ((int,) if kind == "integer" else (int, float))
            and spec["minimum"] <= value <= spec.get("maximum", 2**63 - 1))


def _valid_step(step):
    kind, action = step["kind"], step["action"]
    if action not in _ACTIONS[kind]:
        return False
    if kind == "DIALOG":
        return ("client_text" in step and not step["chain"]
                and set(step) <= {"kind", "action", "chain", "client_text"})
    if "cid" not in step or ("cmd_val" in step) != (kind == "SELECT_STAND"):
        return False
    if "any_deck_copy" in step and (action != "select" or step.get("pos_id") != 15 or "uid" in step):
        return False
    if kind in ("SELECT_TARGET", "SELECT_PLACE") and not {"pos_id", "is_mine"} <= step.keys():
        return False
    if kind == "SELECT_LIST":
        if "pos_id" not in step or "cancelable" not in step:
            return False
        if action == "skip" and not (step["cancelable"] and step.get("count") == 1 and step["chain"]):
            return False
    return True


def _marker():
    return Path(tempfile.gettempdir()) / "extra-hand-sequence.stop"


def request_stop():
    # A second CLI process can interrupt even when the synchronous stdio server is busy.
    _marker().touch()


def _generation():
    try:
        return _marker().stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _resolve(snap, step):
    p = snap.prompt
    if (not snap.connected or snap.error or not snap.in_duel or snap.duel_over
            or not snap.duel_key or not snap.needs_action or not p or not p.signature):
        return None
    if p.kind != step["kind"] or p.raw_data.get("is_card_declare"):
        return None
    if [(c.get("ct"), c.get("controller"), c.get("cid")) for c in snap.chain_stack] != [
        (i, 0, cid) for i, cid in enumerate(step["chain"], 1)
    ]:
        return None
    if any(o.index != i for i, o in enumerate(p.options)):
        return None
    if "count" in step and len(p.options) != step["count"]:
        return None
    if "cancelable" in step and p.cancelable != step["cancelable"]:
        return None
    if "trigger_cid" in step and p.trigger_cid != step["trigger_cid"]:
        return None
    if "client_text" in step and p.raw_data.get("ui_msg" if p.kind == "DIALOG" else "title") != step["client_text"]:
        return None
    if p.kind == "DIALOG":
        if (p.raw_data.get("dialog_kind") != "confirm" or len(p.options) != 2
                or any(o.action_type != "dialog" for o in p.options)):
            return None
        return 0 if step["action"] == "yes" else 1
    if p.kind in ("SELECT_LIST", "SELECT_TARGET") and (p.min_select, p.max_select) != (1, 1):
        return None
    skip = step["action"] == "skip"
    action = "select" if skip else step["action"]
    hits = [o for o in p.options if o.action_type == action and o.cid == step["cid"]
            and all(getattr(o, k) == step[k] for k in ("uid", "pos_id") if k in step)
            and all(o.meta.get(k) == step[k] for k in ("is_mine", "cmd_val") if k in step)]
    if not hits or (len(hits) != 1 and not step.get("any_deck_copy")):
        return None
    return -1 if skip else hits[0].index


def run(actuator: MasterDuelActuator, args: dict[str, Any], signature: str = "",
        guard: Optional[Callable[[DuelSnapshot, int], bool]] = None):
    """Return (completed, localized report, last snapshot). Guard must be side-effect free."""
    if not _valid(args, TOOL["inputSchema"]) or not all(map(_valid_step, args["steps"])):
        return False, tr("sequence.invalid"), None
    steps = args["steps"]
    start = time.monotonic()
    generation = _generation()
    snap = actuator.reader.read_snapshot()
    context = (snap.pid, snap.duel_key, snap.turn, snap.turn_player, snap.phase)
    advanced = 0

    def finish(reason, ok=False):
        return ok, tr("sequence.report", advanced=advanced, total=len(steps),
                      seconds=time.monotonic() - start, reason=reason), snap

    def check(board, index):
        if _generation() != generation:
            return tr("sequence.stopped")
        if time.monotonic() - start >= 30 or board.time_left < args.get("min_time_left", 0):
            return tr("sequence.limit")
        if (board.pid, board.duel_key, board.turn, board.turn_player, board.phase) != context:
            return tr("sequence.changed")
        if _resolve(board, step) != index or (guard and not guard(board, advanced)):
            return tr("sequence.mismatch")
        return ""

    for step in steps:
        try:
            index = _resolve(snap, step)
            if index is None or (signature and snap.prompt.signature != signature):
                return finish(tr("sequence.mismatch"))
            reason = check(snap, index)
            if reason:
                return finish(reason)
            before = snap.prompt.signature
            result = actuator.execute(index=index, expect_signature=before, wait_next=True,
                                      timeout_sec=args.get("timeout_sec", 4),
                                      sequence_check=lambda current: check(current, index))
            snap = result.snapshot
            if not result.ok or not result.advanced or not snap:
                return finish(tr("sequence.unverified", step=advanced + 1, detail=result.message))
            if ((snap.pid, snap.duel_key) != context[:2] or not snap.connected or not snap.in_duel
                    or snap.error or snap.duel_over or not snap.needs_action or not snap.prompt
                    or not snap.prompt.signature or snap.prompt.signature == before):
                return finish(tr("sequence.unverified", step=advanced + 1, detail=tr("sequence.changed")))
            advanced += 1
            signature = ""
        except Exception as exc:
            snap = None
            return finish(tr("sequence.unverified", step=advanced + 1, detail=str(exc)))
    return finish(tr("sequence.done"), True)
