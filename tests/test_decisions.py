import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from md_mcp.actuator import MasterDuelActuator
from md_mcp.reader import _remaining_seconds
from md_mcp.server import MasterDuelMCPServer
from md_mcp.ui_tree import UISnapshot, UIButtonInfo


class TestDecisions(unittest.TestCase):
    def test_timer(self):
        for turn, duel, expected in [(38,210,248),(0,208,208),(90,0,90),(None,60,60),(-1,0,0)]:
            self.assertEqual(_remaining_seconds(turn, duel), expected)

    def test_confirm(self):
        s = MasterDuelMCPServer.__new__(MasterDuelMCPServer)
        s.actuator, s.deck = Mock(), Mock()
        for val in ["false", "true", 1, None, []]:
            self.assertTrue(s.call_tool("md_deck_edit_act", {"action":"craft_card", "confirm":val})["isError"])
            self.assertTrue(s.call_tool("md_surrender", {"confirm":val})["isError"])
        self.assertTrue(s.call_tool("md_surrender", {})["isError"])
        s.actuator.surrender.assert_not_called()
        s.deck.edit_action.assert_not_called()
        s.deck.edit_action.return_value = s.actuator.surrender.return_value = SimpleNamespace(
            ok=True, message="mock", steps=[], snapshot=None, editor_state=None)
        for flag in [True, False]:
            s.call_tool("md_deck_edit_act", {"action":"dismantle_card","confirm":flag})
            self.assertIs(s.deck.edit_action.call_args.kwargs["confirm"], flag)
        self.assertFalse(s.call_tool("md_surrender", {"confirm":True})["isError"])
        s.actuator.surrender.assert_called_once()

    @patch("md_mcp.actuator.IS_WINDOWS", True)
    def test_choice(self):
        for order in ["first","second","invalid","opponent","dialog","ambiguous"]:
            a = MasterDuelActuator.__new__(MasterDuelActuator)
            a.reader, a.win = Mock(), Mock()
            a.reader.ensure_connected.return_value = True, ""
            a._click_button = Mock(return_value=(True, ""))
            home = UISnapshot(connected=True, top_view="ColosseumInfoViewController",
                              dialog_texts=["标准"], buttons=[UIButtonInfo(0,"DUEL",match_label="DUEL",group="ColosseumInfo",btn_ref=1)])
            next_ui = UISnapshot(connected=True, top_view="PvpMenuMatchingViewController",
                                 buttons=[UIButtonInfo(0,"后攻",match_label="后攻",btn_ref=2), UIButtonInfo(1,"先攻",match_label="先攻",btn_ref=3)])
            if order == "opponent":
                next_ui.buttons = []
            if order == "dialog":
                next_ui.dialog_stack = ["Error"]
            if order == "ambiguous":
                next_ui.buttons.append(UIButtonInfo(2,"后攻",match_label="后攻",btn_ref=4))
            a.read_ui = Mock(side_effect=[home,UISnapshot(connected=True,top_view="Unknown"),next_ui,UISnapshot(connected=True,in_duel=True)])
            result = a.click_ui(match="DUEL",turn_order=order if order in ("first","second","invalid") else "first")
            calls = [c.args[1] for c in a._click_button.call_args_list]
            self.assertEqual(calls, {"first":[1,3],"second":[1,2],"invalid":[]}.get(order,[1]))
            self.assertEqual(result.ok, order != "invalid")
