import unittest
from md_mcp.carddb import CardDB


class TestFallbackStats(unittest.TestCase):
    def test_token_and_numeric_stats(self):
        db = CardDB.__new__(CardDB)
        db._cid_cache = {}
        db._cid_map = {
            14793: {"n": "原始生命态衍生物", "atk": "?", "def": "?", "lv": 11},
            1: {"atk": "?", "def": 0},
            2: {"atk": "3000", "def": 600},
            3: {"atk": 0, "def": "?"},
        }
        token = db.get_by_cid(14793)
        self.assertIn("ATK:? DEF:?", token.full_detail())
        self.assertIs(token, db.get_by_cid(14793))
        for cid, expected in [(14793, (-2, -2)), (1, (-2, 0)), (2, (3000, 600)), (3, (0, -2))]:
            info = db.get_by_cid(cid)
            self.assertEqual((info.atk, info.defense), expected)

