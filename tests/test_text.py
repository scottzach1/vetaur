import unittest

from vetaur.text import visible


class Visible(unittest.TestCase):
    def test_escapes_what_a_reader_would_miss(self) -> None:
        for text, expected in (
            ("plain\ttext\n", "plain\ttext\n"),
            ("é ✓ 日本", "é ✓ 日本"),
            ("a\rb", "a<U+000D>b"),
            ("\x1b[2K", "<U+001B>[2K"),
            ("\u202e\u200b\u00a0\u2028", "<U+202E><U+200B><U+00A0><U+2028>"),
            ("\u3164\ufe0f\U000e0041", "<U+3164><U+FE0F><U+E0041>"),
            ("\udcff", "<0xFF>"),
            ("\ue000\u0378", "<U+E000><U+0378>"),
            ("cat <<EOF <file <U <0", "cat <<EOF <file <U <0"),
            ("<U+202E> <0xFF>", "<U+003C>U+202E> <U+003C>0xFF>"),
        ):
            with self.subTest(text=ascii(text)):
                self.assertEqual(visible(text), expected)
