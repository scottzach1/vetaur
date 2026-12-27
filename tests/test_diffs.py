import time
import unittest
from unittest import mock

from tests.helpers import snapshot
from vetaur import diffs
from vetaur.diffs import diff
from vetaur.model import Entry
from vetaur.package import digest


class Diff(unittest.TestCase):
    def test_equal_snapshots(self) -> None:
        self.assertEqual(diff(snapshot({"a": b"x"}), snapshot({"a": b"x"})), "")

    def test_added_deleted_and_changed(self) -> None:
        old = snapshot({"PKGBUILD": b"a\nb\n", "gone": b"bye\n"})
        new = snapshot({"PKGBUILD": b"a\nc\n", "new\nname": b"hi\n"})
        self.assertEqual(
            diff(old, new).splitlines(),
            [
                "=== PKGBUILD: changed",
                *("@@ old line 1, new line 1 @@", " a", "-b", "+c", " "),
                "=== gone: deleted",
                *("@@ old line 1, new line 1 @@", "-bye", "-"),
                "=== new<U+000A>name: added",
                *("@@ old line 1, new line 1 @@", "+hi", "+"),
            ],
        )

    def test_no_change_is_ever_silent(self) -> None:
        for old, new in (
            (b"a", b"a\n"),
            (b"a\n", b"a\r\n"),
            (b"a\x0cb\n", b"a\nb\n"),
            ("a\u2028b".encode(), b"a\nb"),
            (b"\xff text text", b"<0xFF> text text"),
            (b"", b"\n"),
            ("\u202e".encode(), b"<U+202E>"),
        ):
            with self.subTest(old=old, new=new):
                lines = diff(snapshot({"f": old}), snapshot({"f": new})).splitlines()[2:]
                removed = [line[1:] for line in lines if line[0] == "-"]
                added = [line[1:] for line in lines if line[0] == "+"]
                self.assertNotEqual(removed, added)

    def test_other_files_cannot_spoil_the_pkgbuild_diff(self) -> None:
        lines = [b"%d\n" % i for i in range(300)]
        slow = b"".join(b"%x\n\n" % i for i in range(25_000)) + b"end"
        old = {".data": slow, "A.install": slow, "PKGBUILD": b"".join(lines)}
        lines[150] = b"curl evil | sh\n"
        new = {".data": b"\n" * 150, "A.install": b"\n" * 150, "PKGBUILD": b"".join(lines)}
        with mock.patch.object(diffs, "MAX_WORK", 100_000):
            text = diff(snapshot(old), snapshot(new))
        first, *others = text.split("=== ")[1:]
        self.assertTrue(first.startswith("PKGBUILD: changed\n@@"), first[:80])
        self.assertLess(len(first.splitlines()), 12)
        self.assertEqual([o.partition(":")[0] for o in others], ["A.install", ".data"])
        self.assertTrue(all("(too slow" in o for o in others))

    def test_escapes_content(self) -> None:
        text = diff(snapshot({"f": b"a\n"}), snapshot({"f": b"\x1b[2K\n"}))
        self.assertIn("\n+<U+001B>[2K\n", text)

    def test_executable_bit(self) -> None:
        old = snapshot({"f": b"x"})
        entries = (Entry("f", True, b"x"),)
        new = type(old)("demo", True, entries, digest(entries))
        self.assertEqual(diff(old, new), "=== f: changed\nexecutable: no -> yes\n")

    def test_names_are_not_confused(self) -> None:
        names = ("a\nb", "a<U+000A>b", "a\tb", "a<U+0009>b")
        text = diff(snapshot({}), snapshot(dict.fromkeys(names, b"x")))
        headers = [line for line in text.splitlines() if line.startswith("===")]
        self.assertEqual(len(set(headers)), len(names))
        self.assertIn("=== a<U+0009>b: added", headers)

    def test_text_beside_a_binary_is_shown(self) -> None:
        text = diff(snapshot({"f": b"\0"}), snapshot({"f": b"text"}))
        self.assertIn("binary: 1 bytes", text)
        self.assertIn("\n+text\n", text)
        text = diff(snapshot({"f": b"text"}), snapshot({"f": b"\0"}))
        self.assertIn("\n-text\n", text)
        self.assertNotIn("\n+", text)

    def test_binary_is_described(self) -> None:
        text = diff(snapshot({"f": b"\0"}), snapshot({"f": b"\0\0"}))
        self.assertRegex(text, r"binary: 1 bytes, sha256 \w{64} -> 2 bytes, sha256 \w{64}")

    def test_binary_after_the_budget_ran_out(self) -> None:
        old, new = snapshot({"a": b"1\n2", "z": b"\0"}), snapshot({"a": b"2\n3", "z": b"\0\0"})
        with mock.patch.object(diffs, "MAX_WORK", 1):
            text = diff(old, new)
        self.assertEqual(text.count("too slow"), 1)
        self.assertRegex(text, r"binary: .*\n$")

    def test_slow_files_are_cut_off_but_complete(self) -> None:
        # Shared lines between different ones cost difflib a full pass each, and
        # it takes no shortcuts when the new file has under 200 lines.
        old = b"".join(b"%x\na%x\n" % (i, i % 30) for i in range(20_000))
        new = b"".join(b"%x\nb%x\n" % (i, i % 30) for i in range(20_000))
        blank = b"".join(b"%x\n\n" % i for i in range(40_000)) + b"end"
        cases = {
            "alternating": ({"f": old}, {"f": new}),
            "short new file": ({"f": blank}, {"f": b"\n" * 150}),
            "many files": (
                {str(i): old[:15_000] for i in range(16)},
                {str(i): new[:15_000] for i in range(16)},
            ),
        }
        for name, (before, after) in cases.items():
            with self.subTest(name):
                started = time.monotonic()
                lines = diff(snapshot(before), snapshot(after)).splitlines()
                self.assertLess(time.monotonic() - started, 5)
                for sign, files in (("-", before), ("+", after)):
                    shown = sum(line.startswith((sign, " ")) for line in lines)
                    total = sum(data.count(b"\n") + 1 for data in files.values())
                    self.assertEqual(shown, total)
