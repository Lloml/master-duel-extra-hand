import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from md_mcp.deck import DeckManager

CARDS = {"Key Mace": 1, "7 Colored Fish": 2, "灰流丽": 3}


class TestDeckList(unittest.TestCase):
    def parse(self, *cards):
        service = DeckManager.__new__(DeckManager)
        service.resolve_card = lambda q: (CARDS[q], q, q) if q in CARDS else None
        service.db = Mock()
        service.db.get_by_cid.return_value = SimpleNamespace(is_extra=False)
        main, _extra, unknown = service._parse_target_deck_spec(list(cards), None)
        return main, unknown

    def test_ways_to_write_a_count(self):
        for text in ("3 Key Mace", "3x Key Mace", "3 x Key Mace", "Key Mace x3"):
            with self.subTest(text=text):
                self.assertEqual(self.parse(text), ({1: 3}, []))
        self.assertEqual(self.parse("2 灰流丽"), ({3: 2}, []))

    def test_name_starting_with_a_number(self):
        self.assertEqual(self.parse("7 Colored Fish"), ({2: 1}, []))
        self.assertEqual(self.parse("3 7 Colored Fish"), ({2: 3}, []))

    def test_unknown_name_is_reported(self):
        self.assertEqual(self.parse("Key Mace", "3 Kye Mace"), ({1: 1}, ["Kye Mace"]))


if __name__ == "__main__":
    unittest.main()
