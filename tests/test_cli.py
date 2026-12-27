import io
import json
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.cli_case import ROOT, CliCase
from tests.helpers import PKGBUILD
from vetaur import cli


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
        self.edit_reply("true", "false")
        code, output = self.run_cli(typed=("n\n",))
        self.assertEqual(code, 1)
        self.assertIn("could not review everything", output)

    def test_answer_cannot_fake_our_own_lines(self) -> None:
        self.answer("ask")
        self.edit_reply('"y"', '"y\\ndemo: looks fine"')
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
        self.state.parent.mkdir(parents=True)
        self.state.write_text("{")  # Would be the error, if it got as far as that.
        code, output = self.run_cli(typed=("demo\n",))
        self.assertEqual((code, self.count()), (2, 0), output)
        self.assertIn("not the package that paru is about to build", output)

    def test_package_outside_the_aur(self) -> None:
        self.set_origin("https://example.org/demo")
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
        self.edit_reply('"x"', json.dumps("x\n" * 500))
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
        self.set_origin("https://example.org/demo")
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

    def test_prime_goes_on_after_a_failure(self) -> None:
        code, output = self.run_cli("prime", "/nonexistent", ".")
        self.assertEqual((code, self.approved()), (2, True), output)
        self.set_origin("https://example.org/demo")
        self.assertIn("only clones from the AUR", self.run_cli("prime", ".")[1])

    def test_prime_does_one_package_once(self) -> None:
        other = self.clone("other")
        self.set_origin("https://aur.archlinux.org/demo", other)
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


class UnexpectedError(unittest.TestCase):
    def test_is_not_a_pass(self) -> None:
        for number in (signal.SIGTERM, signal.SIGHUP):  # Which `main` replaces.
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        with (
            mock.patch.object(sys, "stdout", io.TextIOWrapper(io.BytesIO())),
            mock.patch.object(sys, "stderr", io.TextIOWrapper(io.BytesIO())),
            mock.patch.object(cli, "load_config", side_effect=RuntimeError("x\x1b")),
            mock.patch.object(cli, "record") as record,
        ):
            self.assertEqual(cli.main(["."]), 2)
        self.assertIn("RuntimeError: x<U+001B>", record.call_args.args[1])
