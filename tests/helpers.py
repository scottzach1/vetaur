"""Builds throwaway packages."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from vetaur.model import Entry, Snapshot
from vetaur.package import digest

PKGBUILD = b"pkgname=demo\npkgver=1\n"


def snapshot(files: dict[str, bytes], pkgbase: str = "demo", *, is_aur: bool = True) -> Snapshot:
    entries = tuple(Entry(path, False, data) for path, data in sorted(files.items()))
    return Snapshot(pkgbase, is_aur, entries, digest(entries))


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)

    def script(self, name: str, text: str) -> Path:
        """Write a program that stands in for a real one."""
        path = self.temp / name
        path.write_text(f"#!/bin/sh\n{text}\n")
        path.chmod(0o755)
        return path

    def assert_gone(self, pid: int) -> None:
        """Wait until a process ended. A container may never clear away the dead one."""
        for _ in range(100):
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
            except FileNotFoundError:
                return
            if state == "Z":
                return
            time.sleep(0.02)
        self.fail("still running")


class PackageCase(TempCase):
    """Gives each test a Git repository that looks like paru's AUR clone."""

    def setUp(self) -> None:
        super().setUp()
        self.dir = self.temp / "demo"
        self.dir.mkdir()
        self.git("init", "-q")
        self.git("remote", "add", "origin", "https://aur.archlinux.org/demo")
        self.write("PKGBUILD", PKGBUILD)

    def git(self, *args: str, stdin: str = "", where: Path | None = None) -> str:
        env = {
            "PATH": "/usr/bin",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{who}_NAME": "Test" for who in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{who}_EMAIL": "test@example.com" for who in ("AUTHOR", "COMMITTER")},
        }
        command = ["/usr/bin/git", "-C", str(where or self.dir), *args]
        result = subprocess.run(
            command, env=env, input=stdin, check=True, capture_output=True, text=True
        )
        return result.stdout

    def set_origin(self, url: str, where: Path | None = None) -> None:
        self.git("remote", "set-url", "origin", url, where=where)

    def write(self, path: str, data: bytes) -> Path:
        """Write a file and track it."""
        file = self.dir / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        self.git("add", "-f", "--", path)
        return file

    def link(self, path: str, target: str) -> None:
        (self.dir / path).symlink_to(target)
        self.git("add", "-f", "--", path)
