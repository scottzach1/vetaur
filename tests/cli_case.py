"""Runs the real commands, with stand-ins for everything outside vetaur."""

import json
import os
import pty
import re
import select
import time
from collections.abc import Iterator
from pathlib import Path

from tests.helpers import PackageCase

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
    """Runs commands on a pseudo-terminal, with stand-ins for Claude, the AUR and pacman."""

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
        self.script(
            "claude", f"echo >>'{self.calls}'\ncat >/dev/null\n{script}\ncat '{self.temp}/reply'"
        )

    def edit_reply(self, old: str, new: str) -> None:
        reply = self.temp / "reply"
        text = reply.read_text()
        self.assertIn(old, text)
        reply.write_text(text.replace(old, new))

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

    def clone(self, name: str, srcinfo: bytes = b"") -> Path:
        """Make another AUR clone beside this one, as in paru's cache."""
        other = self.dir.parent / name
        self.git("clone", "-q", ".", str(other))
        self.set_origin(f"https://aur.archlinux.org/{name}", other)
        if srcinfo:
            (other / ".SRCINFO").write_bytes(srcinfo)
            self.git("commit", "-q", "-a", "-m", "x", where=other)
        return other
