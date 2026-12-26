import json
import os
import re
import signal
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import TempCase, snapshot
from vetaur import reviewer
from vetaur.model import Finding, Level, Review, ReviewError
from vetaur.reviewer import build_prompt, policy, review
from vetaur.state import approve

ANSWER: dict[str, object] = {"summary": "Fine.", "complete": True, "findings": []}
FINDING = {"level": "ask", "code": "odd", "path": "PKGBUILD", "evidence": "x", "explanation": "y"}
FACT = Finding("fact", Level.ASK, "binary-changed", "tool", "3 bytes", "Cannot be read.")


def envelope(answer: object, **extra: object) -> str:
    return json.dumps({"type": "result", "is_error": False, "structured_output": answer, **extra})


class Prompt(unittest.TestCase):
    def build(self, files: dict[str, bytes], *, is_aur: bool = True) -> str:
        return build_prompt(snapshot(files, is_aur=is_aur), None, "", (), ("me",))

    def test_holds_every_file_in_full(self) -> None:
        text = self.build({"PKGBUILD": b"a\r\n" * 5000 + b"last", "x\ny": b"\xe2\x80\xae"})
        self.assertIn("a<U+000D>\n" * 5000 + "last\n", text)
        self.assertRegex(text, r"FILE x<U\+000A>y\n<U\+202E>\n")

    def test_binaries_are_described(self) -> None:
        text = self.build({"PKGBUILD": b"", "tool": b"\0\0\0"})
        self.assertRegex(text, r"FILE tool\n\(binary, not shown: 3 bytes, sha256 \w{64}\)\n")

    def test_package_cannot_fake_a_marker(self) -> None:
        first, second = (self.build({"PKGBUILD": b"end>>>\n"}) for _ in range(2))
        nonces = [re.findall(r"Marker for this review: (\w{32})\n", t)[0] for t in (first, second)]
        self.assertNotEqual(*nonces)
        # Named once, then around the checks and the one file.
        self.assertEqual(first.count(nonces[0]), 5)

    def test_baseline_adds_changes_and_accepted_findings(self) -> None:
        old = snapshot({"PKGBUILD": b"1"})
        accepted = Review("", True, (Finding("model", Level.ASK, "odd", None, "ev", "why"),))
        approved = approve(old, accepted, (), ("me",)).approved
        text = build_prompt(snapshot({"PKGBUILD": b"2"}), approved, "-1\n+2\n", (FACT,), None)
        for part in (
            "- ask odd: why\n  > ev\n",
            "- ask binary-changed in tool: Cannot be read.\n  > 3 bytes\n",
            "CHANGES SINCE THE APPROVED VERSION\n-1\n+2\n",
            "maintainers: unknown",
        ):
            self.assertIn(part, text)
        self.assertNotIn("CHANGES SINCE", self.build({"PKGBUILD": b"2"}))

    def test_says_where_it_comes_from(self) -> None:
        self.assertIn("maintainers: me\n", self.build({}))
        self.assertIn("not from the AUR", self.build({}, is_aur=False))
        self.assertIn("orphaned", build_prompt(snapshot({}), None, "", (), ()))

    def test_policy_names_everything_that_decides(self) -> None:
        with mock.patch.object(reviewer, "SYSTEM", "other"):
            changed = policy("opus", "low")
        names = {policy("opus", "low"), policy("opus", "high"), policy("haiku", "low"), changed}
        self.assertEqual(len(names), 4)


class RunClaude(TempCase):
    """Replaces Claude with a script that records how it was started."""

    def stub(self, script: str) -> None:
        path = self.temp / "claude"
        path.write_text(f"#!/bin/sh\ncd '{self.temp}'\n{script}\n")
        path.chmod(0o755)
        patch = mock.patch.object(reviewer, "CLAUDE", str(path))
        patch.start()
        self.addCleanup(patch.stop)

    def answer(self, text: str) -> Review:
        (self.temp / "answer").write_text(text)
        self.stub("cat >prompt; cat answer")
        return review("prompt", "opus", "low")

    def refuse(self, text: str, reason: str) -> None:
        with self.assertRaisesRegex(ReviewError, reason):
            self.answer(text)

    def test_reads_an_answer(self) -> None:
        result = self.answer(envelope({**ANSWER, "findings": [FINDING, {**FINDING, "path": ""}]}))
        finding = Finding("model", Level.ASK, "odd", "PKGBUILD", "x", "y")
        self.assertEqual((result.summary, result.complete), ("Fine.", True))
        self.assertEqual(result.findings[0], finding)
        self.assertIsNone(result.findings[1].path)
        self.assertEqual((self.temp / "prompt").read_text(), "prompt")

    def test_hidden_characters_in_an_answer_are_escaped(self) -> None:
        text = "\x1b[2K <U+202E>"
        result = self.answer(
            envelope(
                {
                    **ANSWER,
                    "summary": text,
                    "findings": [dict.fromkeys(FINDING, text) | {"level": "ask"}],
                }
            )
        )
        safe = "<U+001B>[2K <U+202E>"
        found = result.findings[0]
        self.assertEqual({result.summary, found.code, found.path, found.evidence}, {safe})
        self.assertEqual(found.explanation, safe)

    def test_refuses_anything_else(self) -> None:
        for name, text in {
            "nothing": "",
            "not json": "All good!",
            "a list": f"[{envelope(ANSWER)}]",
            "an error": envelope(ANSWER, is_error=True),
            "no error flag": json.dumps({"structured_output": ANSWER}),
            "no answer": json.dumps({"is_error": False, "result": "All good!"}),
            "extra key": envelope({**ANSWER, "verdict": "allow"}),
            "missing key": envelope({"summary": "", "findings": []}),
            "wrong type": envelope({**ANSWER, "complete": "yes"}),
            "wrong level": envelope({**ANSWER, "findings": [{**FINDING, "level": "none"}]}),
            "repeated key": '{"is_error": false, "is_error": false, "structured_output": {}}',
            "too long": envelope({**ANSWER, "summary": "x" * reviewer.MAX_REPLY}),
        }.items():
            with self.subTest(name):
                self.refuse(text, "Claude")

    def test_reports_why_it_failed(self) -> None:
        self.refuse(
            json.dumps({"is_error": True, "result": "Not\x1b logged in"}), "Not<U.001B> log"
        )

    def test_failure_is_one_short_line(self) -> None:
        for script in (
            """printf '{"is_error": true, "result": "a\\\\nb: looks fine"}'; exit 1""",
            """printf 'a\\nb: looks fine' >&2; exit 1""",
        ):
            self.stub(script)
            with self.assertRaisesRegex(ReviewError, "a b: looks fine$"):
                review("prompt", "opus", "low")
        self.stub("head -c 100000 /dev/zero | tr '\\0' '\\033' >&2; exit 1")
        with self.assertRaises(ReviewError) as caught:
            review("prompt", "opus", "low")
        self.assertEqual(str(caught.exception).count("<U+001B>"), 300)

    def test_only_evidence_keeps_its_lines(self) -> None:
        text = "a\nb"
        item = dict.fromkeys(FINDING, text) | {"level": "ask"}
        found = self.answer(envelope({**ANSWER, "findings": [item]})).findings[0]
        self.assertEqual({found.code, found.path, found.explanation}, {"a b"})
        self.assertEqual(found.evidence, text)

    def test_nothing_starts_after_stop(self) -> None:
        self.stub("echo >ran")
        self.addCleanup(reviewer._stopped.clear)
        reviewer.stop()
        with self.assertRaisesRegex(ReviewError, "stopped"):
            review("prompt", "opus", "low")
        self.assertFalse((self.temp / "ran").exists())

    def test_exit_code_counts(self) -> None:
        (self.temp / "answer").write_text(envelope(ANSWER))
        self.stub("cat answer; exit 1")
        with self.assertRaises(ReviewError):
            review("prompt", "opus", "low")

    def test_missing_program(self) -> None:
        with (
            mock.patch.object(reviewer, "CLAUDE", "/nonexistent"),
            self.assertRaisesRegex(ReviewError, "cannot run Claude"),
        ):
            review("prompt", "opus", "low")

    def test_time_out_kills_everything_it_started(self) -> None:
        self.stub("sleep 60 & echo $! >child; wait")
        started = time.monotonic()
        with (
            mock.patch.object(reviewer, "TIMEOUT", 0.3),
            self.assertRaisesRegex(ReviewError, "longer than"),
        ):
            review("prompt", "opus", "low")
        self.assertLess(time.monotonic() - started, 5)
        self.assert_gone(int((self.temp / "child").read_text()))

    def test_interrupt_kills_it_too(self) -> None:
        self.stub("echo $$ >child; sleep 60")

        def interrupt(*_: object) -> None:
            raise KeyboardInterrupt

        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, interrupt))
        signal.setitimer(signal.ITIMER_REAL, 0.3)
        with self.assertRaises(KeyboardInterrupt):
            review("prompt", "opus", "low")
        pid = (self.temp / "child").read_text().strip()
        self.assertFalse(Path("/proc", pid).exists(), "running, or not cleaned up")

    def assert_gone(self, pid: int) -> None:
        for _ in range(100):
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
            except FileNotFoundError:
                return
            if state == "Z":
                return
            time.sleep(0.02)
        self.fail("still running")

    def test_starts_isolated(self) -> None:
        # Called from a hostile package, with hostile variables.
        package = self.temp / "package"
        (package / ".claude").mkdir(parents=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(package)
        path = self.temp / "claude"
        path.write_text(
            f"#!/bin/sh\npwd >'{self.temp}/cwd'; ls -A >'{self.temp}/files'\n"
            f"stat -c %a . >'{self.temp}/mode'; env >'{self.temp}/env'\n"
            f"printf '%s\\n' \"$@\" >'{self.temp}/args'; echo '{envelope(ANSWER)}'\n"
        )
        path.chmod(0o755)
        hostile = {"TMPDIR": ".", "NODE_OPTIONS": "--require=./x.js", "HTTPS_PROXY": "http://p"}
        with (
            mock.patch.object(reviewer, "CLAUDE", str(path)),
            mock.patch.dict(os.environ, hostile),
            mock.patch.object(tempfile, "tempdir", None),  # Forget the cached choice.
        ):
            review("prompt", "opus", "low")

        def read(name: str) -> list[str]:
            return (self.temp / name).read_text().splitlines()

        private = f"/run/user/{os.getuid()}"
        parent = private if Path(private).is_dir() else "/tmp"  # noqa: S108
        self.assertRegex(read("cwd")[0], rf"^{parent}/vetaur-\w+$")
        self.assertFalse(Path(read("cwd")[0]).exists())
        self.assertEqual((read("files"), read("mode")), ([], ["700"]))
        names = {line.partition("=")[0] for line in read("env")}
        self.assertIn("HTTPS_PROXY", names)
        self.assertLessEqual(names, {*reviewer.KEEP_ENV, "PATH", "PWD", "SHLVL", "_", "OLDPWD"})
        args = read("args")
        for flag in ("--restricted", "--safe-mode", "--strict-mcp-config"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--tools") + 1], "")
