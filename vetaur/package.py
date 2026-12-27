"""Reads package files without running anything from them."""

import hashlib
import os
import posixpath
import re
import stat
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path

from vetaur.model import Entry, Snapshot, SnapshotError
from vetaur.text import decode, is_invalid, visible_name, visible_text

MAX_TEXT = 256 * 1024
MAX_BINARY = 2 * 1024 * 1024
MAX_FILES = 1000

AUR = "https://aur.archlinux.org/"
SPACE = " \t\r\v\f"
ORIGIN = "remote.origin.url"
PKGBASE = re.compile(r"[a-z0-9][a-z0-9.+_-]*")
MODES = {"100644": False, "100755": True}

# Nothing from the user's own Git setup, and nothing that could start a program.
GIT = ("/usr/bin/git", "--no-pager", "-c", "core.fsmonitor=false")
GIT_ENV = {
    "PATH": "/usr/bin",
    "LC_ALL": "C",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
}


def read_snapshot(directory: Path, *, committed: bool = False) -> Snapshot:
    """Read every tracked file, or raise SnapshotError.

    Reads the working tree, which is what paru is about to build. With
    `committed`, reads HEAD instead, because paru will reset to it.
    """
    pkgbase = aur_pkgbase(directory)
    entries = tuple(sorted(_read(directory, committed), key=lambda e: os.fsencode(e.path)))
    if not any(e.path == "PKGBUILD" for e in entries):
        raise SnapshotError("there is no tracked PKGBUILD")
    _check_size(entries)
    return Snapshot(
        pkgbase=pkgbase or directory.resolve().name,
        is_aur=pkgbase is not None,
        entries=entries,
        digest=digest(entries),
    )


def read_srcinfo(directory: Path, commit: str = "HEAD") -> tuple[Entry, ...]:
    """Read only the committed .SRCINFO, which costs little however large the clone is."""
    record = _git(directory, "ls-tree", "-z", commit, "--", ".SRCINFO")
    if not record:
        return ()
    mode, _, blob = record.partition(b"\t")[0].decode("ascii").split()
    if mode not in MODES or int(_git(directory, "cat-file", "-s", blob)) > MAX_TEXT:
        raise SnapshotError(".SRCINFO is not a file of a normal size")
    return (Entry(".SRCINFO", False, _git(directory, "cat-file", "blob", blob)),)


def older_srcinfo(directory: Path) -> Iterator[tuple[Entry, ...]]:
    """Read each earlier .SRCINFO that was committed, newest first."""
    commits = _git(directory, "log", "-n50", "--format=%H", "HEAD", "--", ".SRCINFO")
    for commit in commits.decode("ascii").split()[1:]:
        yield read_srcinfo(directory, commit)


def digest(entries: Iterable[Entry]) -> str:
    """Hash paths, executable bits and contents. Lengths keep fields apart."""
    result = hashlib.sha256()
    for entry in entries:
        path = os.fsencode(entry.path)
        result.update(b"%d:%b%d:%d:" % (len(path), path, entry.executable, len(entry.data)))
        result.update(entry.data)
    return result.hexdigest()


def critical_paths(entries: Iterable[Entry]) -> frozenset[str]:
    """Paths that run, or describe what runs. These are never treated as binary."""
    entries = tuple(entries)
    named = install_names(entries)
    return frozenset(
        e.path
        for e in entries
        if e.path in {"PKGBUILD", ".SRCINFO"}
        or e.path in named
        or e.path.endswith((".install", ".hook"))
    )


def install_names(entries: Iterable[Entry]) -> frozenset[str]:
    """Return the files that .SRCINFO names as install scripts, spelled as Git does."""
    named = [value for key, value in srcinfo(entries) if key == "install"]
    return frozenset(posixpath.normpath(value) for value in named if value)


def srcinfo(entries: Iterable[Entry]) -> list[tuple[str, str]]:
    """Return the `key = value` lines of .SRCINFO. The package can lie in it."""
    lines = [
        line.partition("=")
        for entry in entries
        if entry.path == ".SRCINFO"
        for line in decode(entry.data).split("\n")
    ]
    return [(key.strip(SPACE), value.strip(SPACE)) for key, equals, value in lines if equals]


def is_binary(entry: Entry, critical: frozenset[str]) -> bool:
    """Treat a file as binary only if over 10% of it is NUL or invalid UTF-8.

    A stray byte must not be enough to hide a script from the review.
    """
    if entry.path in critical:
        return False
    text = decode(entry.data)
    odd = sum(c == "\0" or is_invalid(c) for c in text)
    return odd * 10 > len(entry.data)


def describe(entry: Entry | None) -> str:
    if entry is None:
        return "none"
    return f"{len(entry.data)} bytes, sha256 {hashlib.sha256(entry.data).hexdigest()}"


def aur_pkgbase(directory: Path) -> str | None:
    """Return the package's AUR name, or None if it is not an AUR clone."""
    if _git(directory, "rev-parse", "--show-prefix").strip():
        return None
    settings = os.fsdecode(_git(directory, "config", "--local", "-z", "--list")).split("\0")
    # Git allows several addresses. Joined, they match nothing.
    url = "\n".join(v for k, _, v in (s.partition("\n") for s in settings) if k == ORIGIN)
    if not url.startswith(AUR):
        return None
    name = url.removeprefix(AUR).removesuffix(".git")
    if not PKGBASE.fullmatch(name):
        raise SnapshotError(f"unexpected AUR address: {visible_name(url)}")
    return name


def _read(directory: Path, committed: bool) -> Iterator[Entry]:
    left = MAX_TEXT + MAX_BINARY
    if committed:
        listing = _git(directory, "ls-tree", "-r", "-z", "HEAD")
    else:
        listing = _git(directory, "ls-files", "-s", "-z")
    records = listing.split(b"\0")[:-1]
    if len(records) > MAX_FILES:
        raise SnapshotError(f"more than {MAX_FILES} files")
    try:
        root = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise SnapshotError(f"cannot read the package directory: {error.strerror}") from error
    try:
        for record in records:
            meta, _, raw = record.partition(b"\t")
            fields = meta.decode("ascii").split()
            path = os.fsdecode(raw)
            name = visible_name(path)
            if fields[0] not in MODES:
                raise SnapshotError(f"{name} is a symlink or submodule")
            if committed:
                size = int(_git(directory, "cat-file", "-s", fields[2]))
                if size > left:
                    raise SnapshotError(f"{name} is too large to review")
                data = _git(directory, "cat-file", "blob", fields[2])
                executable = MODES[fields[0]]
            else:
                if fields[2] != "0":
                    raise SnapshotError(f"{name} has an unresolved merge conflict")
                data, executable = _read_file(root, path, left)
            left -= len(data)
            yield Entry(path, executable, data)
    finally:
        os.close(root)


def _read_file(root: int, path: str, limit: int) -> tuple[bytes, bool]:
    """Read a regular file below `root`, following no symlink in any part of it."""
    name = visible_name(path)
    *parents, last = path.split("/")
    held: list[int] = []
    try:
        for part in parents:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            held.append(os.open(part, flags, dir_fd=held[-1] if held else root))
        # O_NONBLOCK, or opening a named pipe would hang.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        held.append(os.open(last, flags, dir_fd=held[-1] if held else root))
        mode = os.fstat(held[-1]).st_mode
        if not stat.S_ISREG(mode):
            raise SnapshotError(f"{name} is not a regular file")
        with os.fdopen(held.pop(), "rb") as file:
            data = file.read(limit + 1)
    except OSError as error:
        raise SnapshotError(f"cannot read {name}: {error.strerror}") from error
    finally:
        for fd in held:
            os.close(fd)
    if len(data) > limit:
        raise SnapshotError(f"{name} is too large to review")
    return data, bool(mode & stat.S_IXUSR)


def _check_size(entries: tuple[Entry, ...]) -> None:
    """Refuse what would not fit in one review. There is no partial review.

    Text counts as it will be shown, because escapes can make it 8 times longer.
    """
    critical = critical_paths(entries)
    text = binary = 0
    for entry in entries:
        text += len(visible_name(entry.path).encode())
        if is_binary(entry, critical):
            binary += len(entry.data)
        else:
            text += len(visible_text(entry.data).encode())
    if text > MAX_TEXT:
        raise SnapshotError(f"{text} bytes of text is over the limit of {MAX_TEXT}")
    if binary > MAX_BINARY:
        raise SnapshotError(f"{binary} bytes of binaries is over the limit of {MAX_BINARY}")


def _git(directory: Path, *args: str) -> bytes:
    command = [*GIT, "-C", os.fspath(directory), *args]
    try:
        result = subprocess.run(
            command, env=GIT_ENV, stdin=subprocess.DEVNULL, capture_output=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SnapshotError(f"git {args[0]} did not run: {type(error).__name__}") from error
    if result.returncode:
        reason = visible_name(decode(result.stderr.strip()[:500]))
        raise SnapshotError(f"git {args[0]} failed: {reason}")
    return result.stdout
