"""Reads and compares package files without running anything from them."""

import difflib
import hashlib
import os
import posixpath
import re
import stat
import subprocess
import unicodedata
from collections.abc import Iterable, Iterator
from pathlib import Path

from vetaur.model import Entry, Snapshot, SnapshotError

MAX_TEXT = 256 * 1024
MAX_BINARY = 2 * 1024 * 1024
MAX_FILES = 1000
# Line comparisons allowed for one package. A file built to be slow could keep
# difflib busy for minutes.
MAX_WORK = 10_000_000

AUR = "https://aur.archlinux.org/"
SPACE = " \t\r\v\f"
TOO_SLOW = "(too slow to match up lines, so all of both versions follows)"
ESCAPE = re.compile(r"<(?=U\+|0x)")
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

# Characters that show as nothing, or as a space, but are not in a category that
# `visible` already escapes.
BLANK = {
    *(0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0),
    *(*range(0x180B, 0x1810), *range(0xFE00, 0xFE10), *range(0xE0000, 0xE1000)),
    *(0x2065, *range(0xFFF0, 0xFFF9)),  # Not assigned, but defined to be invisible.
}
ESCAPED = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp", "Zs"}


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


def read_srcinfo(directory: Path) -> tuple[Entry, ...]:
    """Read only the committed .SRCINFO, which costs little however large the clone is."""
    record = _git(directory, "ls-tree", "-z", "HEAD", "--", ".SRCINFO")
    if not record:
        return ()
    mode, _, blob = record.partition(b"\t")[0].decode("ascii").split()
    if mode not in MODES or int(_git(directory, "cat-file", "-s", blob)) > MAX_TEXT:
        raise SnapshotError(".SRCINFO is not a file of a normal size")
    return (Entry(".SRCINFO", False, _git(directory, "cat-file", "blob", blob)),)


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
        for line in _decode(entry.data).split("\n")
    ]
    return [(key.strip(SPACE), value.strip(SPACE)) for key, equals, value in lines if equals]


def is_binary(entry: Entry, critical: frozenset[str]) -> bool:
    """Treat a file as binary only if over 10% of it is NUL or invalid UTF-8.

    A stray byte must not be enough to hide a script from the review.
    """
    if entry.path in critical:
        return False
    text = _decode(entry.data)
    odd = sum(c == "\0" or "\udc80" <= c <= "\udcff" for c in text)
    return odd * 10 > len(entry.data)


def visible(text: str) -> str:
    """Show control, invisible and undecodable characters as escapes.

    Text that already looks like an escape is escaped too, so that no two
    different texts look the same.
    """
    return harmless(ESCAPE.sub(_escape("<"), text))


def harmless(text: str) -> str:
    """Escape hidden characters only. For text that may already hold escapes."""
    return "".join(c if c in "\n\t " or not _is_hidden(c) else _escape(c) for c in text)


def visible_name(path: str) -> str:
    """Show a path on one line."""
    return visible(path).replace("\n", _escape("\n")).replace("\t", _escape("\t"))


def visible_text(data: bytes) -> str:
    return visible(_decode(data))


def diff(old: Snapshot, new: Snapshot) -> str:
    """Describe every difference between two snapshots."""
    before = {e.path: e for e in old.entries}
    after = {e.path: e for e in new.entries}
    old_critical, new_critical = critical_paths(old.entries), critical_paths(new.entries)
    out: list[str] = []
    budget = _Budget()
    critical = old_critical | new_critical

    def order(path: str) -> tuple[bool, bool, bytes]:
        # What matters most goes first, so other files cannot use up its budget.
        return path != "PKGBUILD", path not in critical, os.fsencode(path)

    for path in sorted(before.keys() | after.keys(), key=order):
        a, b = before.get(path), after.get(path)
        if a == b:
            continue
        name = visible_name(path)
        out.append(f"=== {name}: {'added' if a is None else 'deleted' if b is None else 'changed'}")
        if (a is not None and a.executable) != (b is not None and b.executable):
            out.append(f"executable: {_yes(a)} -> {_yes(b)}")
        before_text, after_text = a.data if a else b"", b.data if b else b""
        if a and is_binary(a, old_critical):
            before_text = b""
        if b and is_binary(b, new_critical):
            after_text = b""
        if before_text != (a.data if a else b"") or after_text != (b.data if b else b""):
            out.append(f"binary: {describe(a)} -> {describe(b)}")
        if before_text != after_text:
            out += _diff_lines(before_text, after_text, budget)
    return "".join(f"{line}\n" for line in out)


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
        reason = visible_name(_decode(result.stderr.strip()[:500]))
        raise SnapshotError(f"git {args[0]} failed: {reason}")
    return result.stdout


def _decode(data: bytes) -> str:
    """Decode without losing anything: invalid bytes become lone surrogates."""
    return data.decode("utf-8", "surrogateescape")


def _is_hidden(char: str) -> bool:
    return unicodedata.category(char) in ESCAPED or ord(char) in BLANK


def _escape(char: str) -> str:
    code = ord(char)
    return f"<0x{code - 0xDC00:02X}>" if 0xDC80 <= code <= 0xDCFF else f"<U+{code:04X}>"


def _yes(entry: Entry | None) -> str:
    return "none" if entry is None else "yes" if entry.executable else "no"


def _lines(data: bytes) -> list[str]:
    # Not splitlines(), which also splits on characters that Bash does not.
    return _decode(data).split("\n") if data else []


class _Budget:
    """Counts line comparisons, across every file of a package."""

    def __init__(self) -> None:
        self.left = MAX_WORK


class _TooSlowError(Exception):
    pass


class _Matcher(difflib.SequenceMatcher[str]):
    """Stops when the budget runs out. Counting, unlike a clock, is repeatable."""

    a: list[str]
    b2j: dict[str, list[int]]  # Where each line occurs in b.

    def __init__(self, a: list[str], b: list[str], budget: _Budget) -> None:
        super().__init__(None, a, b)
        self.budget = budget

    def find_longest_match(
        self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None
    ) -> difflib.Match:
        # difflib looks at every place in b where each of these lines occurs.
        self.budget.left -= sum(1 + len(self.b2j.get(line, ())) for line in self.a[alo:ahi])
        if self.budget.left < 0:
            raise _TooSlowError
        return super().find_longest_match(alo, ahi, blo, bhi)


def _diff_lines(old: bytes, new: bytes, budget: _Budget) -> Iterator[str]:
    """Compare the real content, and escape only what is shown.

    The last line is empty when the file ends in a newline, so a missing one also
    shows up.
    """
    a, b = _lines(old), _lines(new)
    try:
        groups = list(_Matcher(a, b, budget).get_grouped_opcodes())
    except _TooSlowError:
        yield TOO_SLOW
        groups = [[("replace", 0, len(a), 0, len(b))]]
    for group in groups:
        yield f"@@ old line {group[0][1] + 1}, new line {group[0][3] + 1} @@"
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                yield from (f" {visible(line)}" for line in a[a1:a2])
            else:
                yield from (f"-{visible(line)}" for line in a[a1:a2])
                yield from (f"+{visible(line)}" for line in b[b1:b2])
