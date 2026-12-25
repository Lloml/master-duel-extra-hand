"""Offline md_sequence regressions. Exercise real dispatch, execute and polling."""
import sys
import unittest
from dataclasses import replace
from itertools import count
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from md_mcp import actuator, i18n, sequence
from md_mcp.server import MasterDuelMCPServer, TOOLS_SCHEMA
from md_mcp.state import DuelSnapshot, PendingPrompt, PromptOption


PLAY = dict(kind="IDLE", action="action", cid=101, chain=[])
PICK = dict(kind="SELECT_LIST", action="select", cid=202, pos_id=15, cancelable=False, chain=[101])
SKIP = dict(PICK, action="skip", count=1, cancelable=True)
ANSWER = dict(kind="DIALOG", action="no", client_text="发动效果？", chain=[])


def board(sig, step=PLAY, cards=None):
    kind = step["kind"]
    if kind == "DIALOG":
        options = [PromptOption(i, "dialog", label) for i, label in enumerate(("Yes", "No"))]
        raw = dict(dialog_kind="confirm", ui_msg=step["client_text"])
    else:
        action = "select" if step["action"] == "skip" else step["action"]
        options = [PromptOption(i, action, str(cid), cid=cid, uid=uid,
                                pos_id=step.get("pos_id", 13), meta={"is_mine": True})
                   for i, (cid, uid) in enumerate(cards or [(step["cid"], 10)])]
        raw = {}
    prompt = PendingPrompt(sig, kind, 0, "", "", options=options, raw_data=raw,
                           cancelable=step.get("cancelable", False))
    chain = [dict(ct=i, controller=0, cid=cid) for i, cid in enumerate(step["chain"], 1)]
    return DuelSnapshot(connected=True, in_duel=True, needs_action=True, pid=42, duel_key="duel",
                        turn=1, phase=2, time_left=120, prompt=prompt, chain_stack=chain)


class TestSequence(unittest.TestCase):
    def setUp(self):
        def patched(module, name, value):
            patcher = patch.object(module, name, value)
            self.addCleanup(patcher.stop)
            return patcher.start()

        # No real marker, process, window, input or delays, even on Windows.
        marker = Mock()
        marker.stat.return_value.st_mtime_ns = 1
        marker.touch.side_effect = lambda: setattr(marker.stat.return_value, "st_mtime_ns", 2)
        patched(sequence, "_marker", Mock(return_value=marker))
        clock = Mock()
        clock.monotonic.side_effect = count(0, 0.05)
        patched(sequence, "time", clock)
        patched(actuator, "time", clock)
        patched(actuator, "IS_WINDOWS", True)
        patched(actuator, "Win32Controller", Mock())
        self.reader = Mock(_pid=42)
        self.reader.ensure_connected.return_value = True, ""
        self.a = actuator.MasterDuelActuator(self.reader)
        self.a.execute = Mock(wraps=self.a.execute)
        self.a._wait_input_ready = Mock()
        self.a._exit_field_viewing_if_needed = Mock()
        self.a._command_submitted = Mock(return_value=False)
        self.a._reclick_if_lost = Mock(return_value=True)
        self.a._exec_card_command = Mock(return_value=(True, ""))
        self.a._exec_select_list = Mock(return_value=(True, ""))
        self.a._exec_select_target = Mock(return_value=(True, ""))
        self.a._exec_dialog = Mock(return_value=(True, ""))
        self.server = MasterDuelMCPServer.__new__(MasterDuelMCPServer)
        self.server.actuator = self.a
        self.server._last_prompt_sig = ""
        self.server.db, self.server.view = Mock(), Mock()
        self.server.view.render.return_value = ("<board>", None)

    def call(self, steps, reads, *, ok=False, **args):
        self.reader.read_snapshot.side_effect = reads
        result = self.server.call_tool("md_sequence", dict(steps=steps, **args))
        text = result["content"][0]["text"]
        self.assertIs(result["isError"], not ok, text)
        return text

    def test_success_re_resolves_indices_and_renders_last_board(self):
        self.assertEqual([t for t in TOOLS_SCHEMA if t["name"] == "md_sequence"], [sequence.TOOL])
        self.assertEqual(sequence.TOOL["description"], i18n.tr("sequence.help"))
        a = board("a", PICK, [(202, 10), (303, 11)])
        b = board("b", PICK, [(303, 11), (202, 10)])
        c = board("c")
        self.server._last_prompt_sig = "a"
        # Initial read, pre-click read, two matching post-click reads, then repeat.
        text = self.call([PICK, PICK], [a, a, b, b, b, c, c], ok=True,
                         timeout_sec=1.5, include_extra=True)
        self.assertIn("2/2", text)
        self.assertTrue(text.endswith(i18n.tr("sequence.done") + "\n<board>"))
        calls = [c.kwargs for c in self.a.execute.call_args_list]
        self.assertEqual([(k["index"], k["expect_signature"], k["timeout_sec"]) for k in calls],
                         [(0, "a", 1.5), (1, "b", 1.5)])
        self.assertEqual([c.args[2] for c in self.a._exec_select_list.call_args_list], [[0], [1]])
        for click in self.a._exec_select_list.call_args_list:
            self.assertIs(click.kwargs["retry"], False)
        self.assertEqual(self.server._last_prompt_sig, "c")
        self.server.view.render.assert_called_once_with(c, self.server.db, include_extra=True, commit_seen=True)

    def test_duplicates_require_uid_or_explicit_deck_copy(self):
        a = board("a", PICK, [(202, 7), (202, 8)])
        b = board("b")
        self.assertIn(i18n.tr("sequence.mismatch"), self.call([PICK], [a]))
        self.a.execute.assert_not_called()
        for step, index in [(dict(PICK, uid=8), 1), (dict(PICK, any_deck_copy=True), 0)]:
            with self.subTest(step=step):
                self.server._last_prompt_sig = "a"
                self.call([step], [a, a, b, b], ok=True)
                self.assertEqual(self.a._exec_select_list.call_args.args[2], [index])

    def test_inserted_chain_stops_before_second_click(self):
        a, b = board("a"), board("b", PICK)
        b.chain_stack.append(dict(ct=2, cid=303, controller=1))
        text = self.call([PLAY, PICK], [a, a, b, b])
        self.assertIn("1/2", text)
        self.assertIn(i18n.tr("sequence.mismatch"), text)
        self.a.execute.assert_called_once()
        self.a._exec_select_list.assert_not_called()
        self.assertEqual(self.server._last_prompt_sig, "b")

    def test_skip_only_exact_cancelable_singleton(self):
        a, b = board("a", SKIP), board("b")
        for wrong in [board("a", PICK), board("a", SKIP, [(202, 7), (303, 8)]),
                      board("a", SKIP, [(303, 7)]), replace(a, chain_stack=[])]:
            with self.subTest(prompt=wrong.prompt):
                self.assertIn(i18n.tr("sequence.mismatch"), self.call([SKIP], [wrong]))
        self.a.execute.assert_not_called()
        self.call([SKIP], [a, a, b, b], ok=True)
        self.assertEqual(self.a.execute.call_args.kwargs["index"], -1)
        self.assertEqual(self.a._exec_select_list.call_args.args[2:4], ([], True))

    def test_invalid_later_step_never_reads_or_clicks(self):
        for bad in [dict(PLAY, index=0), dict(PLAY, cid=True), dict(PLAY, action="select"),
                    dict(PICK, pos_id=13, any_deck_copy=True), dict(SKIP, chain=[]),
                    dict(SKIP, count=2), dict(ANSWER, client_text=" "), dict(ANSWER, chain=[101])]:
            with self.subTest(bad=bad):
                self.assertEqual(self.call([PLAY, bad], []), i18n.tr("sequence.invalid"))
        self.reader.read_snapshot.assert_not_called()
        self.a.execute.assert_not_called()
        self.server.view.render.assert_not_called()

    def test_stale_server_signature_and_changed_pre_click_signature(self):
        a, b = board("a"), board("b")
        self.server._last_prompt_sig = "old"
        self.assertIn(i18n.tr("sequence.mismatch"), self.call([PLAY], [a]))
        self.a.execute.assert_not_called()
        self.assertEqual(self.server._last_prompt_sig, "a")
        text = self.call([PLAY], [a, b])
        self.assertIn(i18n.tr("act.prompt_changed"), text)
        self.a._exec_card_command.assert_not_called()
        self.assertEqual(self.server._last_prompt_sig, "b")

    def test_same_signature_rechecks_window_before_click(self):
        a = board("a", PICK, [(202, 10), (303, 11)])
        changed = board("a", PICK, [(303, 11), (202, 10)])
        dialog = board("a", ANSWER)
        for step, first, reread in [
            (PICK, a, changed),
            (PICK, a, replace(a, chain_stack=[dict(ct=1, cid=101, controller=1)])),
            (ANSWER, dialog, board("a", dict(ANSWER, client_text="结束回合？"))),
        ]:
            with self.subTest(reread=reread.prompt):
                self.assertIn(i18n.tr("sequence.mismatch"), self.call([step], [first, reread]))
        self.a._exec_select_list.assert_not_called()
        self.a._exec_dialog.assert_not_called()
        self.a._exit_field_viewing_if_needed.assert_not_called()

    def test_transient_window_requires_two_matching_reads(self):
        a, transient, b = board("a", ANSWER), board("transient"), board("b", PICK)
        self.call([ANSWER], [a, a, transient, b, b, b], ok=True)
        self.assertEqual(self.reader.read_snapshot.call_count, 6)
        self.assertEqual(self.a._exec_dialog.call_args.args[1].index, 1)
        self.assertEqual(self.server._last_prompt_sig, "b")

    def test_real_execute_timeout_never_retries(self):
        a = board("a")
        self.reader.read_snapshot.return_value = a
        text = self.call([PLAY, PLAY], None, timeout_sec=0.5)
        self.assertIn("0/2", text)
        self.assertIn(i18n.tr("sequence.unverified", step=1, detail=i18n.tr("act.no_change")), text)
        self.assertGreater(self.reader.read_snapshot.call_count, 3)
        self.a.execute.assert_called_once()
        self.a._exec_card_command.assert_called_once()
        self.assertIs(self.a._exec_card_command.call_args.kwargs["retry"], False)
        self.a._reclick_if_lost.assert_not_called()

    def test_target_disables_retry(self):
        target = dict(kind="SELECT_TARGET", action="target", chain=[], cid=101, pos_id=0, is_mine=True)
        a, b = board("a", target), board("b")
        self.call([target], [a, a, b, b], ok=True)
        self.assertIs(self.a._exec_select_target.call_args.kwargs["retry"], False)

    def test_request_stop_during_window_wait(self):
        self.a._wait_input_ready.side_effect = lambda **kw: sequence.request_stop()
        a = board("a")
        self.assertIn(i18n.tr("sequence.stopped"), self.call([PLAY], [a, a]))
        self.a._exec_card_command.assert_not_called()

    def test_request_stop_between_steps_preserves_confirmed_progress(self):
        a, b = board("a"), board("b", PICK)

        def reads():
            yield a
            yield a
            sequence.request_stop()
            yield b
            yield b

        text = self.call([PLAY, PICK], reads())
        self.assertIn("1/2", text)
        self.assertIn(i18n.tr("sequence.stopped"), text)
        self.a.execute.assert_called_once()
        self.a._exec_select_list.assert_not_called()

    def test_guard_rechecks_fresh_window_at_current_step(self):
        a, b = board("a"), board("b", PICK)
        changed = replace(b, log_size=1)
        self.reader.read_snapshot.side_effect = [a, a, b, b, changed]
        guard = Mock(side_effect=lambda snap, step: snap.log_size == 0)
        result = self.server._tool_sequence({"steps": [PLAY, PICK]}, guard=guard)
        self.assertTrue(result["isError"])
        self.assertIn(i18n.tr("sequence.mismatch"), result["content"][0]["text"])
        self.assertEqual(guard.call_args_list, [call(a, 0), call(a, 0), call(b, 1), call(changed, 1)])
        self.a._exec_select_list.assert_not_called()

    def test_last_step_cannot_be_confirmed_by_another_duel(self):
        a, b = board("a"), replace(board("b"), duel_key="new")
        text = self.call([PLAY], [a, a, b, b])
        self.assertIn("0/1", text)
        self.assertIn(i18n.tr("sequence.changed"), text)

    def test_context_and_timer_rechecked_before_click(self):
        a = board("a")
        for change, reason in [({"turn": 2}, "changed"), ({"phase": 3}, "changed"),
                               ({"duel_key": "new"}, "changed"), ({"pid": 43}, "changed"),
                               ({"time_left": 9}, "limit")]:
            with self.subTest(change=change):
                text = self.call([PLAY], [a, replace(a, **change)], min_time_left=10)
                self.assertIn(i18n.tr("sequence." + reason), text)
        self.a._exec_card_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
