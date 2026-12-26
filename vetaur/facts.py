"""Checks that need no judgement. The model can add to them, never overrule them."""

import itertools
import re
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path

from vetaur.model import Entry, Finding, Level, Snapshot
from vetaur.package import (
    BLANK,
    TOO_SLOW,
    critical_paths,
    describe,
    is_binary,
    srcinfo,
    visible_name,
)
from vetaur.state import Approval

PACMAN = Path("/var/lib/pacman/local")
AGENT_FILES = {".claude", "CLAUDE.md", "AGENTS.md", ".mcp.json", ".envrc", ".vscode"}
MAX_EVIDENCE = 200

# Shared hosts, and which part of the path names the owner.
FORGES = {
    "github.com": 0,
    "raw.githubusercontent.com": 0,
    "gist.github.com": 0,
    "gist.githubusercontent.com": 0,
    "codeload.github.com": 0,
    "api.github.com": 1,
    "gitlab.com": 0,
    "codeberg.org": 0,
    "bitbucket.org": 0,
    "git.sr.ht": 0,
}
URL = re.compile(r"([a-z][a-z0-9+]*)://([A-Za-z0-9.-]+)(?::\d+)?(?:/([^?#]*))?(?:[?#].*)?")
OWNER = re.compile(r"~?[A-Za-z0-9_][A-Za-z0-9._-]*")
VCS = re.compile(r"(?:git|svn|hg|bzr|fossil)(?:\+|://)")
SECURE = {"https", "ssh", "sftp"}

# A fact before it is compared with the baseline: code, path and evidence.
type Key = tuple[str, str | None, str]

RULES: dict[str, tuple[Level, str]] = {
    "nul-byte": (Level.BLOCK, "Bash drops NUL bytes, so what runs is not what is shown."),
    "hidden-text": (Level.BLOCK, "Invisible characters can make code read differently."),
    "agent-config": (Level.BLOCK, "Coding agents and editors can run this by themselves."),
    "maintainer-changed": (Level.ASK, "Someone else can now change this package."),
    "maintainer-unknown": (Level.ASK, "The maintainers could not be compared."),
    "first-install": (Level.ASK, "You have not approved or installed this package before."),
    "source-origin-added": (Level.ASK, "It downloads from a place it did not use before."),
    "install-script-added": (Level.ASK, "It would run as root when installed."),
    "binary-changed": (Level.ASK, "Nobody can review this file by reading it."),
    "diff-too-slow": (Level.ASK, "A file seems built to make its changes hard to compare."),
    "invalid-utf8": (Level.ASK, "It has bytes that are not text."),
    "checksum-skipped": (Level.NOTE, "makepkg will not check this download."),
}


def find_facts(
    snapshot: Snapshot,
    approved: Approval | None,
    changes: str,
    maintainers: tuple[str, ...] | None,
    *,
    installed: bool,
) -> tuple[Finding, ...]:
    """Check a package against what the user last approved.

    `changes` is the diff between the two, and is empty without a baseline.
    """
    old = approved.snapshot if approved else None
    keys = [*_history(approved, maintainers, installed=installed)] if snapshot.is_aur else []
    if TOO_SLOW in changes.split("\n"):
        keys.append(("diff-too-slow", None, ""))
    if old:
        # Compare with the approved files, not the approved facts. Otherwise an
        # accepted oddity would be skipped once, forgotten, and asked about again.
        for check in (_origins, _install_scripts):
            keys += _added(check, old, snapshot)
    for check in (_agent_files, _binaries, _skipped, _odd_lines):
        keys += _added(check, old, snapshot)
    return tuple(_merge(keys, critical_paths(snapshot.entries)))


def installed_pkgbases() -> frozenset[str]:
    """Read pacman's own records. The package could claim any name."""
    names: set[str] = set()
    for file in PACMAN.glob("*/desc"):
        lines = file.read_text(errors="replace").split("\n")
        names.update(b for a, b in itertools.pairwise(lines) if a == "%BASE%")
    return frozenset(names)


def _added(
    check: Callable[[Snapshot], Iterator[Key]], old: Snapshot | None, new: Snapshot
) -> list[Key]:
    known = set(check(old)) if old else set[Key]()
    return [key for key in dict.fromkeys(check(new)) if key not in known]


def _merge(keys: list[Key], critical: frozenset[str]) -> Iterator[Finding]:
    """Make one finding for each code and file, however often it occurs."""
    grouped: dict[tuple[str, str | None], list[str]] = {}
    for code, path, evidence in keys:
        grouped.setdefault((code, path), []).append(evidence)
    for (code, path), items in grouped.items():
        level, explanation = RULES[code]
        if code == "hidden-text" and path not in critical:
            level = Level.NOTE
        evidence = visible_name(items[0])
        if len(evidence) > MAX_EVIDENCE:
            evidence = evidence[:MAX_EVIDENCE] + "..."
        if len(items) > 1:
            evidence += f" (and {len(items) - 1} more)"
        yield Finding("fact", level, code, path, evidence, explanation)


def _history(
    approved: Approval | None, maintainers: tuple[str, ...] | None, *, installed: bool
) -> Iterator[Key]:
    if not approved and not installed:
        yield "first-install", None, ""
    if maintainers is None:
        yield "maintainer-unknown", None, "the AUR did not answer"
    elif approved and approved.maintainers is None:
        yield "maintainer-unknown", None, "they were not known at the last approval"
    elif approved and set(approved.maintainers or ()) != set(maintainers):
        before, after = approved.maintainers or ("nobody",), maintainers or ("nobody",)
        yield "maintainer-changed", None, f"{', '.join(before)} -> {', '.join(after)}"


def _odd_lines(snapshot: Snapshot) -> Iterator[Key]:
    critical = critical_paths(snapshot.entries)
    for entry in snapshot.entries:
        if is_binary(entry, critical):
            continue
        for line in entry.data.decode("utf-8", "surrogateescape").split("\n"):
            if entry.path in critical:
                if "\0" in line:
                    yield "nul-byte", entry.path, line
                if any("\udc80" <= c <= "\udcff" for c in line):
                    yield "invalid-utf8", entry.path, line
            if not line.isascii() and any(_is_invisible(c) for c in line):
                yield "hidden-text", entry.path, line


def _is_invisible(char: str) -> bool:
    # U+FE0F only makes an emoji colourful.
    return char != "\ufe0f" and (unicodedata.category(char) == "Cf" or ord(char) in BLANK)


def _agent_files(snapshot: Snapshot) -> Iterator[Key]:
    for entry in snapshot.entries:
        if not AGENT_FILES.isdisjoint(entry.path.split("/")):
            yield "agent-config", entry.path, describe(entry)


def _binaries(snapshot: Snapshot) -> Iterator[Key]:
    critical = critical_paths(snapshot.entries)
    for entry in snapshot.entries:
        if is_binary(entry, critical):
            yield "binary-changed", entry.path, describe(entry)


def _install_scripts(snapshot: Snapshot) -> Iterator[Key]:
    for path in sorted(critical_paths(snapshot.entries) - {"PKGBUILD", ".SRCINFO"}):
        yield "install-script-added", path, ""


def _origins(snapshot: Snapshot) -> Iterator[Key]:
    for source, _ in _sources(snapshot.entries):
        yield "source-origin-added", ".SRCINFO", _origin(source)


def _skipped(snapshot: Snapshot) -> Iterator[Key]:
    for source, checked in _sources(snapshot.entries):
        signature = source.endswith((".sig", ".asc", ".sign"))
        if not (checked or signature or VCS.match(source)):
            yield "checksum-skipped", ".SRCINFO", _origin(source)


def _sources(entries: tuple[Entry, ...]) -> Iterator[tuple[str, bool]]:
    """Return each download in .SRCINFO, and whether it has a checksum."""
    arrays: dict[str, list[str]] = {}
    for key, value in srcinfo(entries):
        arrays.setdefault(key, []).append(value)
    for key, values in arrays.items():
        name, _, arch = key.partition("_")
        if name != "source":
            continue
        suffix = f"sums_{arch}" if arch else "sums"
        sums = [v for k, v in arrays.items() if k.endswith(suffix)]
        for index, value in enumerate(values):
            # The same test as makepkg's get_protocol(). Its file name goes first.
            if "://" in value or "lp:" in value:
                url = value.partition("::")[2]
                source = url if "://" in url else value
                yield source, any(s[index : index + 1] not in ([], ["SKIP"]) for s in sums)


def _origin(source: str) -> str:
    """Return the host, with the owner on shared forges.

    Anything unusual, such as a user name or "..", is returned whole. It then
    counts as new, instead of being read differently here than by curl or git.
    """
    match = URL.fullmatch(source)
    if not match:
        return source
    scheme, host, path = match[1].rpartition("+")[2], match[2].lower(), match[3] or ""
    origin = host
    if host in FORGES:
        parts = path.split("/")
        owner = parts[FORGES[host]] if len(parts) > FORGES[host] else ""
        if ".." in parts or "." in parts or "%" in path or not OWNER.fullmatch(owner):
            return source
        origin = f"{host}/{owner.lower()}"
    return origin if scheme in SECURE else f"{scheme}://{origin}"
