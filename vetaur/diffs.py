"""Compares two versions of a package."""

import difflib
import os
from collections.abc import Iterator

from vetaur.model import Entry, Snapshot
from vetaur.package import critical_paths, describe, is_binary
from vetaur.text import decode, visible, visible_name

# Line comparisons allowed for one package. A file built to be slow could keep
# difflib busy for minutes.
MAX_WORK = 10_000_000
TOO_SLOW = "(too slow to match up lines, so all of both versions follows)"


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
        a_binary = a is not None and is_binary(a, old_critical)
        b_binary = b is not None and is_binary(b, new_critical)
        if a_binary or b_binary:
            out.append(f"binary: {describe(a)} -> {describe(b)}")
        a_text = b"" if a is None or a_binary else a.data
        b_text = b"" if b is None or b_binary else b.data
        if a_text != b_text:
            out += _diff_lines(a_text, b_text, budget)
    return "".join(f"{line}\n" for line in out)


def _yes(entry: Entry | None) -> str:
    return "none" if entry is None else "yes" if entry.executable else "no"


def _lines(data: bytes) -> list[str]:
    # Not splitlines(), which also splits on characters that Bash does not.
    return decode(data).split("\n") if data else []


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
