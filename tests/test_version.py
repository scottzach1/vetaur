import os
import time
from unittest import mock

from tests.cli_case import CliCase
from tests.helpers import PKGBUILD, PackageCase
from vetaur import package, version


class Version(CliCase):
    def test_says_when_there_is_a_newer_one(self) -> None:
        for outdated, text in ((True, "newer vetaur. To get"), (False, "Up to"), (None, "Cannot")):
            with self.subTest(outdated):
                self.outdated = outdated
                code, output = self.run_cli("version")
                self.assertEqual(code, 0)
                self.assertIn(text, output)
                self.assertEqual(
                    "newer vetaur. To get" in self.run_cli("prime", ".")[1], outdated is True
                )
        self.outdated = True
        self.write("PKGBUILD", PKGBUILD + b"#\n")
        self.assertIn("newer vetaur. To get", self.run_cli()[1])
        self.assertNotIn("newer vetaur", self.run_cli()[1], "unchanged packages are quick")


class Origin(PackageCase):
    def test_origin_that_does_not_answer(self) -> None:
        # Git runs this as the program that connects, so it stands in for a stalled ssh.
        self.script("ssh", f"echo $$ $SSH_AUTH_SOCK $HTTPS_PROXY >'{self.temp}/ran'\nsleep 30")
        self.git("config", "core.sshCommand", "x")
        self.set_origin("ssh://git@example.org/x")
        started = time.monotonic()
        with (
            mock.patch.object(version, "HERE", self.dir),
            mock.patch.object(version, "TIMEOUT", 0.5),
            mock.patch.dict(os.environ, SSH_AUTH_SOCK="agent", HTTPS_PROXY="proxy"),
            mock.patch.dict(package.GIT_ENV, PATH=f"{self.temp}:/usr/bin"),
        ):
            self.assertIsNone(version.outdated())
        self.assertLess(time.monotonic() - started, 5)
        pid, *passed = (self.temp / "ran").read_text().split()
        self.assertEqual(passed, ["agent", "proxy"])
        self.assert_gone(int(pid))

    def test_compares_with_the_origin(self) -> None:
        self.git("commit", "-q", "-m", "x")
        self.git("branch", "-M", "main")
        copy = self.temp / "copy"
        self.git("clone", "-q", str(self.dir), str(copy))
        with mock.patch.object(version, "HERE", copy):
            self.addCleanup(version.installed.cache_clear)
            version.installed.cache_clear()
            self.assertRegex(version.installed(), "^[0-9a-f]{7,}$")
            self.assertIs(version.outdated(), False)
            (copy / "PKGBUILD").write_text("changed")
            version.installed.cache_clear()
            self.assertRegex(version.installed(), "^[0-9a-f]{7,}-dirty$")
            self.git("commit", "-q", "--allow-empty", "-m", "y")
            self.assertIs(version.outdated(), True)
            self.git("pull", "-q", where=copy)
            self.assertIs(version.outdated(), False)
            self.git("reset", "-q", "--hard", "HEAD~1")  # The copy is ahead.
            self.assertIs(version.outdated(), False)
            self.dir.rename(self.temp / "gone")
            self.assertIsNone(version.outdated())
        with mock.patch.object(version, "HERE", self.temp):
            version.installed.cache_clear()
            self.assertEqual(version.installed(), "unknown")
            self.assertIsNone(version.outdated())
