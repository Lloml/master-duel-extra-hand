import unittest

from md_mcp.ui_tree import has_keyword


class KeywordTest(unittest.TestCase):
    def test_latin_words_stand_alone_and_cjk_matches_anywhere(self) -> None:
        for text, word, expected in (
            ("OK", "ok", True),
            ("点击OK", "ok", True),
            ("Look", "ok", False),
            ("No", "no", True),
            ("Now", "no", False),
            ("确认删除", "确认", True),
        ):
            with self.subTest(text=text, word=word):
                self.assertEqual(has_keyword(text, (word,)), expected)


if __name__ == "__main__":
    unittest.main()
