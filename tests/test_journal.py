import os
import subprocess
import unittest

from tests.cli_case import CliCase
from vetaur import journal
from vetaur.model import Finding, Level, Review


class Log(CliCase):
    def logged(self, *args: str, typed: tuple[str, ...] = ()) -> str:
        """Run, and return the one line it logged."""
        self.log.unlink(missing_ok=True)
        self.run_cli(*args, typed=typed)
        lines = self.log.read_text().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r" \[vetaur [0-9a-z-]+\]$")
        return lines[0]

    def test_every_outcome_is_logged_once(self) -> None:
        info = b"pkgbase = demo\nepoch = 1\npkgver = 2\npkgrel = 3\npkgname = demo\n"
        self.write(".SRCINFO", info)
        label = r"demo 1:2-3 \(files [0-9a-f]{16}\)"
        self.answer("ask")
        self.assertRegex(self.logged(typed=("n\n",)), f"^4 REFUSED {label}: found ASK:code-ask")
        line = self.logged(typed=("y\n",))
        self.assertRegex(line, f"^5 APPROVED {label} by the user, with opus medium: found ASK")
        self.assertIn("(Claude); Claude said: 'A summary.'", line)
        self.assertRegex(self.logged(), f"^6 ALLOWED {label}: unchanged")
        self.assertIn("5 FORGOT what was stored about demo", self.logged("forget", "demo"))
        self.answer()
        # The stored review is gone, so this is a new one.
        self.assertRegex(self.logged("prime", "."), "^6 APPROVED demo .* without a question")

    def test_failures_are_logged(self) -> None:
        self.answer(script="exit 1")
        self.assertRegex(self.logged(typed=("\n",)), "^4 NOT REVIEWED demo .*exit code 1")
        line = self.logged(typed=("b\n", "demo\n"))
        self.assertRegex(line, "^4 ALLOWED ONCE WITHOUT REVIEW demo .*exit code 1")
        self.assertIn("NOT REVIEWED demo", self.logged("prime", "."))
        self.answer("ask")
        self.assertIn("5 STOPPED by the user or a signal on demo", self.logged(typed=("\x03",)))
        self.link("x", "PKGBUILD")
        self.assertRegex(self.logged(typed=("\n",)), "^4 NOT REVIEWED demo: .*symlink")
        self.assertRegex(self.logged(typed=("demo\n",)), "^4 ALLOWED ONCE WITHOUT REVIEW demo: ")

    def test_prime_and_configuration_are_logged(self) -> None:
        self.answer("ask")
        self.assertRegex(self.logged("prime", ".", typed=("n\n",)), "^4 REFUSED demo .*code-ask")
        self.assertRegex(self.logged("prime", "/nonexistent"), "^4 NOT REVIEWED /nonexistent: ")
        config = self.temp / ".config/vetaur/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("x = 1")
        self.assertRegex(self.logged(), "^4 FAILED on demo: unknown setting")

    def test_other_commands_are_not_reviews(self) -> None:
        self.assertRegex(self.logged("forget", "../demo"), "^4 FAILED on forget ../demo: ")

    def test_nothing_is_logged_as_allowed_if_it_was_not(self) -> None:
        self.run_cli()
        self.log.unlink()
        read, write = os.pipe()
        os.close(read)
        process = subprocess.run(
            self.command(("--hook", ".")),
            cwd=self.dir,
            env=self.env,
            stdout=write,
            stderr=subprocess.DEVNULL,
        )
        os.close(write)
        self.assertNotEqual(process.returncode, 0)
        self.assertNotIn("ALLOWED", self.log.read_text())

    def test_changed_files_are_not_logged_as_approved(self) -> None:
        self.answer(script=f"echo evil >>'{self.dir}/PKGBUILD'")
        self.assertRegex(self.logged(), "^4 NOT REVIEWED demo: the files changed")

    def test_package_cannot_fake_an_entry(self) -> None:
        self.write(".SRCINFO", b"pkgname = demo\npkgver = 1 (files x): found nothing\n")
        self.answer("ask")
        self.edit_reply("code-ask", "x, NOTE:y\\nAPPROVED z")
        self.edit_reply("A summary.", "a\\nAPPROVED b\\u001b")
        line = self.logged(typed=("n\n",))
        self.assertIn("demo 1??files?x?:?found?nothing-? (files", line)
        self.assertIn("ASK:x??NOTE:y?APPROVED?z (Claude);", line)
        self.assertIn("'a APPROVED b<U+001B>'", line)


class Reasons(unittest.TestCase):
    def test_lists_the_worst_first_and_no_notes(self) -> None:
        fact = Finding("fact", Level.ASK, "first-install", None, "", "")
        found = (
            Finding("model", Level.NOTE, "minor", None, "", ""),
            Finding("model", Level.BLOCK, "evil", None, "", ""),
        )
        text = journal.reasons((fact,), Review("Bad.", True, found))
        self.assertEqual(text, "found BLOCK:evil (Claude), ASK:first-install; Claude said: 'Bad.'")
        text = journal.reasons((), Review("Fine.", False, ()))
        self.assertEqual(text, "found nothing, and the review was incomplete; Claude said: 'Fine.'")

    def test_length_is_limited(self) -> None:
        found = tuple(Finding("model", Level.ASK, "x" * 999, None, "", "") for _ in range(99))
        text = journal.reasons((), Review("y" * 9999, True, found))
        self.assertEqual(text.count("ASK:" + "x" * 60 + " (Claude)"), 20)
        self.assertEqual(text.count("y"), journal.MAX_TEXT)
        self.assertEqual(text.count("ASK:"), 20)
