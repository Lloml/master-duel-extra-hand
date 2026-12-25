import unittest

from md_mcp.i18n import available_languages, check_catalog


class LocaleTest(unittest.TestCase):
    def check(self, position: int) -> None:
        for lang in available_languages():
            with self.subTest(lang=lang):
                self.assertEqual(check_catalog(lang)[position], [])

    def test_every_entry_is_translated(self) -> None:
        self.check(0)

    def test_no_entry_is_unknown(self) -> None:
        self.check(1)

    def test_placeholders_match(self) -> None:
        self.check(2)


if __name__ == "__main__":
    unittest.main()
