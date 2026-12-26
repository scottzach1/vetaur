"""Runs the real launcher on a pseudo-terminal, with a stand-in for Claude."""

import json
import os
import pty
import re
import select
import signal
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

from tests.helpers import PKGBUILD, PackageCase
from vetaur import cli, package, version

ROOT = Path(__file__).resolve().parent.parent
# The launcher, but with a test AUR, pacman and Claude in place of the real ones.
START = """
import sys
sys.path.insert(0, {root!r})
from pathlib import Path
import syslog
from vetaur import aur, cli, facts, reviewer, version
people = {maintainers!r}
aur.lookup = lambda *_: None if people is None else aur.Info(people, 7, 86400 * 365, 86400 * 366)
facts.PACMAN = Path({temp!r}, "pacman")
reviewer.CLAUDE = {claude!r}
reviewer.TIMEOUT = 5
version.outdated = lambda: {outdated!r}
def write(priority, text):
    with open({log!r}, "a") as file:
        print(priority, text, file=file)
syslog.syslog = write
sys.exit(cli.main(sys.argv[1:]))
"""


class CliCase(PackageCase):
    def setUp(self) -> None:
        super().setUp()
        self.write(".SRCINFO", b"pkgbase = demo\n\npkgname = demo\n\npkgname = demo-docs\n")
        self.git("commit", "-q", "-m", "x")
        (self.temp / "pacman/demo-1-1").mkdir(parents=True)
        (self.temp / "pacman/demo-1-1/desc").write_text("%BASE%\ndemo\n")
        self.maintainers: tuple[str, ...] | None = ("me",)
        self.outdated: bool | None = False
        self.log = self.temp / "log"
        self.env = {
            "PATH": "/usr/bin",
            "HOME": str(self.temp),
            "XDG_STATE_HOME": str(self.temp / "state"),
            "PKGBASE": "demo",
        }
        self.state = self.temp / "state/vetaur/demo.json"
        self.calls = self.temp / "calls"
        self.answer()

    def answer(self, *levels: str, script: str = "") -> None:
        """Set what Claude replies: a finding for each level."""
        found = [
            {
                "level": v,
                "code": f"code-{v}",
                "path": "PKGBUILD",
                "evidence": "x",
                "explanation": "y",
            }
            for v in levels
        ]
        answer = {"summary": "A summary.", "complete": True, "findings": found}
        (self.temp / "reply").write_text(
            json.dumps({"is_error": False, "structured_output": answer})
        )
        claude = self.temp / "claude"
        claude.write_text(
            f"#!/bin/sh\necho >>'{self.calls}'\ncat >/dev/null\n{script}\ncat '{self.temp}/reply'\n"
        )
        claude.chmod(0o755)

    def count(self) -> int:
        return self.calls.read_text().count("\n") if self.calls.exists() else 0

    def command(self, args: tuple[str, ...]) -> list[str]:
        start = START.format(
            root=str(ROOT),
            temp=str(self.temp),
            claude=str(self.temp / "claude"),
            maintainers=self.maintainers,
            outdated=self.outdated,
            log=str(self.log),
        )
        return ["/usr/bin/python3", "-I", "-c", start, *args]

    def run_cli(
        self, *args: str, typed: tuple[str, ...] = (), early: str = "", quiet: bool = False
    ) -> tuple[int, str]:
        """Run on a terminal, and type one answer each time it asks something."""
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.dir)
            if quiet:
                os.dup2(os.open("/dev/null", os.O_WRONLY), 1)
            command = self.command(args or ("--hook", "."))
            os.execve(command[0], command, self.env)
        answers = iter(typed)
        if early:
            os.write(fd, early.encode())
        output = "".join(self.converse(fd, answers))
        os.close(fd)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(list(answers), [], f"not everything was asked:\n{output}")
        return os.waitstatus_to_exitcode(status), output.replace("\r\n", "\n")

    def converse(self, fd: int, answers: Iterator[str]) -> Iterator[str]:
        deadline = time.monotonic() + 15
        line = ""
        while time.monotonic() < deadline:
            if not select.select([fd], [], [], 0.05)[0]:
                # Questions are the only output that leaves a line open.
                if re.search(r"(: |\? )$", line):
                    line = ""
                    os.write(fd, next(answers, "\x04").encode())
                continue
            try:
                data = os.read(fd, 65536).decode(errors="replace")
            except OSError:  # How a terminal reports that the program is gone.
                return
            if not data:
                return
            line = (line + data).rpartition("\n")[2]
            yield data
        self.fail("it did not finish")

    def approved(self) -> bool:
        return self.state.exists() and json.loads(self.state.read_text())["approved"] is not None


class Hook(CliCase):
    def test_pass_is_remembered_and_costs_nothing_again(self) -> None:
        code, output = self.run_cli()
        self.assertEqual((code, self.count(), self.approved()), (0, 1, True), output)
        self.assertIn("demo: looks fine", output)
        self.assertIn("not the software it downloads", output)
        before = self.state.stat().st_mtime_ns
        self.maintainers = None  # It must not even be looked up.
        code, output = self.run_cli()
        self.assertEqual((code, self.count()), (0, 1), output)
        self.assertEqual(self.state.stat().st_mtime_ns, before)

    def test_ask(self) -> None:
        self.answer("ask")
        for typed in ("n\n", "\n", "\x04", "yikes\n", "demo\n"):
            with self.subTest(typed=typed):
                code, output = self.run_cli(typed=(typed,))
                self.assertEqual((code, self.approved()), (1, False), output)
                self.assertIn("--ignore demo,demo-docs", output)
        self.assertEqual(self.count(), 1, "a refusal must not roll the dice again")
        code, _ = self.run_cli(typed=("y\n",))
        self.assertEqual((code, self.approved(), self.count()), (0, True, 1))

    def test_block_needs_the_name(self) -> None:
        self.answer("note", "block", "ask")
        code, output = self.run_cli(typed=("y\n",))
        self.assertEqual((code, self.approved()), (1, False))
        self.assertLess(output.index("code-note"), output.index("code-ask"))
        self.assertLess(output.index("code-ask"), output.index("code-block"))
        self.assertEqual(self.run_cli(typed=("demo\n",))[0], 0)
        self.assertTrue(self.approved())

    def test_facts_count(self) -> None:
        self.maintainers = None
        code, output = self.run_cli(typed=("n\n",))
        self.assertEqual(code, 1)
        self.assertIn("maintainer-unknown", output)

    def test_shows_the_diff(self) -> None:
        self.run_cli()
        self.write("PKGBUILD", PKGBUILD + b"echo \x1b[2K\n")
        self.answer("ask")
        code, output = self.run_cli(typed=("?\n", "y\n"))
        self.assertEqual(code, 0)
        self.assertIn("+echo <U+001B>[2K\n", output)
        self.assertNotIn("+pkgname", output)

    def test_ignores_what_was_typed_before_the_question(self) -> None:
        self.answer("ask", script="sleep 0.3")
        code, output = self.run_cli(early="y\n", typed=("n\n",))
        self.assertEqual(code, 1, output)

    def test_failed_review(self) -> None:
        self.answer(script="exit 1")
        for typed in (("\n",), ("r\n", "n\n"), ("b\n", "y\n"), ("?\n", "\x04")):
            with self.subTest(typed=typed):
                code, output = self.run_cli(typed=typed)
                self.assertEqual(code, 2, output)
                self.assertIn("NOT reviewed", output)
                self.assertNotIn("refused", output)
                self.assertIn("--ignore demo,demo-docs", output)
        code, output = self.run_cli(typed=("b\n", "demo\n"))
        self.assertEqual(code, 0, output)
        self.assertFalse(self.state.exists(), "building once must store nothing")

    def test_package_that_cannot_be_read(self) -> None:
        self.link("x", "PKGBUILD")
        code, output = self.run_cli(typed=("y\n",))
        self.assertEqual((code, self.count()), (2, 0))
        self.assertIn("symlink", output)
        self.assertIn("--ignore demo\n", output)
        self.assertEqual(self.run_cli(typed=("demo\n",))[0], 0)
        self.assertFalse(self.state.exists())

    def test_damaged_state(self) -> None:
        self.state.parent.mkdir(parents=True)
        self.state.write_text("{")
        code, output = self.run_cli(typed=("\n",))
        self.assertEqual(code, 2)
        self.assertIn("vetaur forget demo", output)
        self.assertEqual(self.state.read_text(), "{")

    def test_missing_name_is_not_a_typed_name(self) -> None:
        self.link("x", "PKGBUILD")
        del self.env["PKGBASE"]
        code, output = self.run_cli()
        self.assertEqual(code, 2)
        self.assertNotIn("--ignore", output)

    def test_directory_without_the_hook(self) -> None:
        self.env["PKGBASE"] = "other"  # Only means something in the hook.
        self.assertEqual(self.run_cli(str(self.dir))[0], 0)

    def test_only_suggests_valid_names(self) -> None:
        self.write(".SRCINFO", b"pkgname = demo\npkgname = x --noconfirm\n")
        self.answer("ask")
        self.assertIn("--ignore demo\n", self.run_cli(typed=("n\n",))[1])

    def test_incomplete_review(self) -> None:
        reply = self.temp / "reply"
        reply.write_text(reply.read_text().replace("true", "false"))
        code, output = self.run_cli(typed=("n\n",))
        self.assertEqual(code, 1)
        self.assertIn("could not review everything", output)

    def test_answer_cannot_fake_our_own_lines(self) -> None:
        self.answer("ask")
        reply = self.temp / "reply"
        reply.write_text(reply.read_text().replace('"y"', '"y\\ndemo: looks fine"'))
        output = self.run_cli(typed=("n\n",))[1]
        self.assertIn("y demo: looks fine", output)
        self.assertNotIn("\ndemo: looks fine", output)

    def test_asks_on_the_terminal_when_output_goes_elsewhere(self) -> None:
        self.answer("ask")
        code, output = self.run_cli(typed=("y\n",), quiet=True)
        self.assertEqual(code, 0)
        self.assertTrue(output.startswith("Allow it?"), output)

    def test_change_during_the_review(self) -> None:
        self.answer(script=f"echo evil >>'{self.dir}/PKGBUILD'")
        code, output = self.run_cli()
        self.assertEqual((code, self.approved()), (2, False), output)
        self.assertIn("changed during the review", output)

    def test_change_during_the_question(self) -> None:
        self.answer(script=f"echo evil >>'{self.dir}/PKGBUILD'; exit 1")
        code, output = self.run_cli(typed=("b\n", "demo\n"))
        self.assertEqual(code, 2, output)
        self.assertIn("changed during the review", output)

    def test_other_package_than_paru_builds(self) -> None:
        self.env["PKGBASE"] = "other"
        code, output = self.run_cli(typed=("demo\n",))
        self.assertEqual((code, self.count()), (2, 0), output)

    def test_package_outside_the_aur(self) -> None:
        self.git("remote", "set-url", "origin", "https://example.org/demo")
        code, output = self.run_cli()
        self.assertEqual((code, self.state.exists()), (0, False), output)
        self.assertIn("paru has already run code", output)
        self.assertIn("does not track", output)

    def test_ctrl_c(self) -> None:
        self.answer("ask")
        code, output = self.run_cli(typed=("\x03",))
        self.assertEqual((code, self.approved()), (1, False))
        self.assertIn("stopped, so nothing was approved", output)

    def test_answer_cannot_bury_a_fact(self) -> None:
        self.maintainers = None
        self.answer(*["note"] * 500, *["ask"] * 40)
        reply = self.temp / "reply"
        reply.write_text(reply.read_text().replace('"x"', json.dumps("x\n" * 500)))
        output = self.run_cli(typed=("n\n",))[1]
        self.assertIn("520 less serious findings are not shown", output)
        self.assertNotIn("code-note", output)
        self.assertIn("and 491 more lines", output)
        self.assertLess(output.count("\n"), 300)
        self.assertGreater(output.index("maintainer-unknown"), output.rindex("code-ask"))
        self.assertLess(output[output.index("maintainer-unknown") :].count("\n"), 10)

    def test_facts_say_how_many_are_left_out(self) -> None:
        self.write("PKGBUILD", PKGBUILD + b"".join(b"#%d\0\n" % i for i in range(50)))
        output = self.run_cli(typed=("n\n",))[1]
        self.assertIn("and 40 more\n", output)
        self.assertNotIn("more lines", output)

    def test_notes_are_only_named(self) -> None:
        self.answer("note")
        output = self.run_cli()[1]
        self.assertIn("code-note", output)
        self.assertNotIn("> x", output)

    def test_any_name_can_be_typed(self) -> None:
        self.answer("block")
        self.git("remote", "set-url", "origin", "https://example.org/demo")
        for name in ("d", "r", " demo "):
            with self.subTest(name=name):
                self.write(".SRCINFO", f"pkgbase = {name}\n".encode())
                self.env["PKGBASE"] = name
                target = self.temp / name
                self.dir.rename(target)
                self.dir = target
                code, output = self.run_cli(typed=(f"{name}\n",))
                self.assertEqual(code, 0, output)

    def test_without_a_terminal(self) -> None:
        def run() -> int:
            return subprocess.run(
                self.command(("--hook", ".")),
                cwd=self.dir,
                env=self.env,
                input=b"y\ndemo\n",
                capture_output=True,
                start_new_session=True,
            ).returncode

        self.answer("ask")
        self.assertEqual((run(), self.approved()), (1, False))
        for text, reply, code in (
            (b"1", {"levels": ("block",)}, 1),
            (b"2", {"script": "exit 1"}, 2),
        ):
            self.write("PKGBUILD", PKGBUILD + b"#" + text)
            self.answer(*reply.get("levels", ()), script=str(reply.get("script", "")))
            self.assertEqual((run(), self.approved()), (code, False))
        self.write("PKGBUILD", PKGBUILD + b"\n")
        self.answer()
        self.assertEqual((run(), self.approved()), (0, True))

    def test_runs_nothing_from_the_package(self) -> None:
        marker = self.temp / "ran"
        self.write("PKGBUILD", PKGBUILD + f"touch '{marker}'\n".encode())
        for name in ("json", "re", "os", "vetaur", "tomllib", "difflib"):
            self.write(f"{name}.py", f"open({str(marker)!r}, 'w')\n".encode())
        subprocess.run(["/usr/bin/python3", "-c", "import json"], cwd=self.dir)
        self.assertTrue(marker.exists(), "the control did not run")
        marker.unlink()
        code, output = self.run_cli()
        self.assertEqual(code, 0, output)
        # And the real launcher, up to where it needs the network.
        launcher = subprocess.run(
            [ROOT / "bin/vetaur"], cwd=self.dir, env=self.env, capture_output=True, text=True
        )
        self.assertEqual(launcher.returncode, 3, launcher.stderr)
        self.assertIn("usage", launcher.stderr)
        self.assertFalse(marker.exists())


class Commands(CliCase):
    def test_usage(self) -> None:
        for args in (
            ("--help",),
            ("prime",),
            ("forget",),
            ("--hook",),
            ("a", "b"),
            ("forget", "a", "b"),
        ):
            with self.subTest(args=args):
                code, output = self.run_cli(*args)
                self.assertEqual(code, 3)
                self.assertIn("usage: vetaur", output)

    def test_forget(self) -> None:
        self.run_cli()
        self.assertEqual(self.run_cli("forget", "demo")[0], 0)
        self.assertFalse(self.state.exists())
        self.assertIn("Nothing was stored", self.run_cli("forget", "demo")[1])
        self.assertEqual(self.run_cli("forget", "../demo")[0], 2)

    def test_unexpected_error_is_not_a_pass(self) -> None:
        with (
            mock.patch.object(cli, "load_config", side_effect=RuntimeError("x\x1b")),
            mock.patch.object(cli, "record") as record,
        ):
            self.assertEqual(cli.main(["."]), 2)
        self.assertIn("RuntimeError: x<U+001B>", record.call_args.args[1])

    def clone(self, name: str, srcinfo: bytes = b"") -> Path:
        """Make another AUR clone beside this one, as in paru's cache."""
        other = self.dir.parent / name
        self.git("clone", "-q", ".", str(other))
        git = ["/usr/bin/git", "-C", str(other), "-c", "user.name=x", "-c", "user.email=x@x"]
        url = f"https://aur.archlinux.org/{name}"
        subprocess.run([*git, "remote", "set-url", "origin", url], check=True)
        if srcinfo:
            (other / ".SRCINFO").write_bytes(srcinfo)
            subprocess.run([*git, "commit", "-q", "-a", "-m", "x"], check=True)
        return other

    def test_prime(self) -> None:
        # Left over from a build. paru resets it, so it must not be approved.
        self.write("PKGBUILD", b"pkgver=9\n")
        code, output = self.run_cli("prime", ".")
        self.assertEqual((code, self.count(), self.approved()), (0, 1, True), output)
        self.git("checkout", "-q", "-f", "HEAD", "--", ".")
        code, output = self.run_cli()
        self.assertEqual((code, self.count()), (0, 1), output)

    def test_prime_skips_what_is_not_installed(self) -> None:
        other = self.clone("other", b"x" * 300_000)  # Too large to review.
        code, output = self.run_cli("prime", ".", str(other))
        self.assertEqual((code, self.count()), (0, 1), output)
        self.assertIn("not installed: other\n", output)

    def test_explains_a_new_package(self) -> None:
        other = self.clone(
            "other", b"pkgbase = other\npkgname = other\nprovides = tool=2\ndepends = tool\n"
        )
        self.env["PKGBASE"] = "other"

        def run(answer: str) -> tuple[int, str]:
            return self.run_cli("--hook", str(other), typed=(answer,))

        code, output = run("n\n")
        self.assertEqual(code, 1)
        for text in (
            "nothing suspicious found, but it is new here",
            "it is probably one you asked for",
            "On the AUR: maintained by me, first submitted 1971-01-01",
            "7 votes",
            "Do you want this package?",
        ):
            self.assertIn(text, output)
        self.clone("wants", b"pkgname = wants\nmakedepends_x86_64 = tool>=1\n")
        self.clone("ignores", b"pkgname = ignores\noptdepends = tool\n")
        self.assertIn("as a dependency: wants (as tool)\n", run("n\n")[1])
        self.clone("direct", b"pkgname = direct\ndepends = other\n")
        self.assertIn("as a dependency: direct, wants (as tool)\n", run("n\n")[1])
        self.assertEqual(run("y\n")[0], 0)

    def test_neighbours_do_not_mislead(self) -> None:
        other = self.clone("other", b"pkgname = other\nprovides = >=1\nprovides = x \x1b[2K\n")
        self.env["PKGBASE"] = "other"
        # An empty dependency matches nothing, and neither does its own clone.
        self.clone("split", b"pkgname = split\ndepends =\ndepends = x \x1b[2K\n")
        renamed = self.clone("renamed", b"pkgname = other\ndepends = other\n")
        url = "https://aur.archlinux.org/other"
        subprocess.run(
            ["/usr/bin/git", "-C", str(renamed), "remote", "set-url", "origin", url], check=True
        )
        ours = self.clone("ours", b"pkgname = ours\ndepends = other\n")
        url = "https://example.org/ours"
        subprocess.run(
            ["/usr/bin/git", "-C", str(ours), "remote", "set-url", "origin", url], check=True
        )
        output = self.run_cli("--hook", str(other), typed=("n\n",))[1]
        self.assertIn("probably one you asked for", output)
        # A clone that cannot be read may well need it, so nothing is claimed.
        (self.dir.parent / "broken/.git").mkdir(parents=True)
        output = self.run_cli("--hook", str(other), typed=("n\n",))[1]
        self.assertNotIn("paru's cache", output)
        large = b"pkgname = large\ndepends = other\n"
        clone = self.clone("large", large)
        (clone / "PKGBUILD").write_bytes(b"x" * 300_000)
        self.git(
            "-C", str(clone), "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qam", "x"
        )
        output = self.run_cli("--hook", str(other), typed=("n\n",))[1]
        self.assertIn("as a dependency: large\n", output)
        self.addCleanup(self.dir.parent.chmod, 0o700)
        self.dir.parent.chmod(0o100)
        code, output = self.run_cli("--hook", str(other), typed=("n\n",))
        self.assertEqual(code, 1, output)
        self.assertNotIn("paru's cache", output)

    def test_new_package_with_a_concern_is_not_called_clean(self) -> None:
        other = self.clone("other")
        self.answer("ask")
        reply = self.temp / "reply"
        reply.write_text(reply.read_text().replace("code-ask", "first-install"))
        output = self.run_cli(str(other), typed=("n\n",))[1]
        self.assertNotIn("nothing suspicious", output)
        self.assertIn("Allow it?", output)
        self.answer()
        reply.write_text(reply.read_text().replace("true", "false"))
        (other / "PKGBUILD").write_bytes(PKGBUILD + b"#\n")
        self.assertIn("Allow it?", self.run_cli(str(other), typed=("n\n",))[1])

    def test_prime_goes_on_after_a_failure(self) -> None:
        code, output = self.run_cli("prime", "/nonexistent", ".")
        self.assertEqual((code, self.approved()), (2, True), output)
        self.git("remote", "set-url", "origin", "https://example.org/demo")
        self.assertIn("only clones from the AUR", self.run_cli("prime", ".")[1])

    def test_prime_does_one_package_once(self) -> None:
        other = self.temp / "other"
        self.git("clone", "-q", ".", str(other))
        url = "https://aur.archlinux.org/demo"
        subprocess.run(
            ["/usr/bin/git", "-C", str(other), "remote", "set-url", "origin", url], check=True
        )
        code, output = self.run_cli("prime", ".", str(other))
        self.assertEqual((code, self.count(), self.approved()), (0, 1, True), output)
        self.assertIn("demo was already given", output)

    def test_signals_stop_prime_and_claude(self) -> None:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(number):
                self.stop_with(number)

    def stop_with(self, number: signal.Signals) -> None:
        child = self.temp / "child"
        self.answer(script=f"echo $$ >'{child}'; sleep 30")
        child.unlink(missing_ok=True)
        started = time.monotonic()
        process = subprocess.Popen(
            self.command(("prime", ".")), cwd=self.dir, env=self.env, stdout=subprocess.DEVNULL
        )
        while not (child.exists() and child.read_text()):
            time.sleep(0.02)
        process.send_signal(number)
        self.assertEqual(process.wait(), 1)
        self.assertLess(time.monotonic() - started, 4)
        self.assertFalse(Path("/proc", child.read_text().strip()).exists())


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
        reply = self.temp / "reply"
        text = reply.read_text().replace("code-ask", "x, NOTE:y\\nAPPROVED z")
        reply.write_text(text.replace("A summary.", "a\\nAPPROVED b\\u001b"))
        line = self.logged(typed=("n\n",))
        self.assertIn("demo 1??files?x?:?found?nothing-? (files", line)
        self.assertIn("ASK:x??NOTE:y?APPROVED?z (Claude);", line)
        self.assertIn("'a APPROVED b<U+001B>'", line)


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

    def test_origin_that_does_not_answer(self) -> None:
        # Git runs this as the program that connects, so it stands in for a stalled ssh.
        ssh = self.temp / "ssh"
        ssh.write_text(
            f"#!/bin/sh\necho $$ $SSH_AUTH_SOCK $HTTPS_PROXY >'{self.temp}/ran'\nsleep 30\n"
        )
        ssh.chmod(0o755)
        self.git("config", "core.sshCommand", "x")
        self.git("remote", "set-url", "origin", "ssh://git@example.org/x")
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
        for _ in range(100):
            if not Path("/proc", pid).exists():
                break
            time.sleep(0.02)
        self.assertFalse(Path("/proc", pid).exists(), "left running")

    def test_compares_with_the_origin(self) -> None:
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
            self.git("-C", str(copy), "pull", "-q")
            self.assertIs(version.outdated(), False)
            self.git("reset", "-q", "--hard", "HEAD~1")  # The copy is ahead.
            self.assertIs(version.outdated(), False)
            self.dir.rename(self.temp / "gone")
            self.assertIsNone(version.outdated())
        with mock.patch.object(version, "HERE", self.temp):
            version.installed.cache_clear()
            self.assertEqual(version.installed(), "unknown")
            self.assertIsNone(version.outdated())


class Configuration(CliCase):
    def load(self, text: str) -> cli.Config:
        path = self.temp / ".config/vetaur/config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        # A relative directory would be inside the package.
        with mock.patch.dict(os.environ, HOME=str(self.temp), XDG_CONFIG_HOME="."):
            return cli.load_config()

    def test_defaults_and_values(self) -> None:
        self.assertEqual(self.load(""), cli.Config("opus", "medium"))
        config = self.load('model = "claude-opus-5-6"\neffort = "high"\n')
        self.assertEqual(config, cli.Config("claude-opus-5-6", "high"))

    def test_mistakes_are_errors(self) -> None:
        for text in (
            'modle = "opus"',
            "model = 1",
            'model = "--dangerously-skip-permissions"',
            'model = ""',
            'effort = "none"',
            "effort = []",
            "model",
        ):
            with self.subTest(text=text), self.assertRaises(cli.ConfigError):
                self.load(text)
        self.assertEqual(self.run_cli()[0], 3)
