"""Checks that need no judgement. The model can add to them, never overrule them."""

import itertools
import re
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from vetaur.model import Entry, Finding, Level, Snapshot, SnapshotError
from vetaur.package import (
    BLANK,
    PKGBASE,
    TOO_SLOW,
    aur_pkgbase,
    critical_paths,
    describe,
    install_names,
    is_binary,
    read_srcinfo,
    srcinfo,
    visible_name,
)
from vetaur.state import Approval

PACMAN = Path("/var/lib/pacman/local")
AGENT_FILES = {".claude", "CLAUDE.md", "AGENTS.md", ".mcp.json", ".envrc", ".vscode"}
MAX_SHOWN = 10
MAX_LINE = 300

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
NOT_OWNERS = {"api", "raw"}
DEPENDS = {"depends", "makedepends", "checkdepends"}
URL = re.compile(r"([a-z][a-z0-9+]*)://([A-Za-z0-9.-]+)(?::\d+)?(?:/([^?#]*))?(?:[?#].*)?")
OWNER = re.compile(r"~?[A-Za-z0-9_][A-Za-z0-9._-]*")
VCS = re.compile(r"(?:git|svn|hg|bzr|fossil)(?:\+|://)")
SECURE = {"https", "ssh"}
SIGNATURES = (".sig", ".sign", ".asc")
SUMS = ("ck", "md5", "sha1", "sha224", "sha256", "sha384", "sha512", "b2")

# A fact before it is compared with the baseline: code, path and evidence.
type Key = tuple[str, str | None, str]

RULES: dict[str, tuple[Level, str]] = {
    "nul-byte": (Level.BLOCK, "Bash drops NUL bytes, so what runs is not what is shown."),
    "hidden-text": (Level.BLOCK, "Invisible characters can make code read differently."),
    "hidden-text-elsewhere": (Level.NOTE, "Invisible characters, in a file that does not run."),
    "agent-config": (Level.BLOCK, "Coding agents and editors can run this by themselves."),
    "maintainer-changed": (Level.ASK, "Someone else can now change this package."),
    "maintainer-unknown": (Level.ASK, "The maintainers could not be compared."),
    "first-install": (Level.ASK, "It is not installed, and you have not approved it before."),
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
    return tuple(_merge(keys))


def installed_pkgbases() -> frozenset[str]:
    """Read pacman's own records. The package could claim any name."""
    names: set[str] = set()
    for file in PACMAN.glob("*/desc"):
        lines = file.read_text(errors="replace").split("\n")
        names.update(b for a, b in itertools.pairwise(lines) if a == "%BASE%")
    return frozenset(names)


def needed_by(snapshot: Snapshot, clones: Path) -> dict[str, str] | None:
    """Return which other AUR clones list this package as a dependency, and as what.

    paru fetches everything before it builds, so this explains a dependency. It is
    only shown, because packages can claim anything, such as to provide "glibc".
    None means that some clones could not be read and the others do not list it.
    """
    own = srcinfo(snapshot.entries)
    names = {value for key, value in own if key == "pkgname"}
    names |= {_bare(value) for key, value in own if key.partition("_")[0] == "provides"}
    names = {name for name in names if PKGBASE.fullmatch(name)}
    found: dict[str, str] = {}
    unknown = False
    try:
        directories = sorted(path for path in clones.iterdir() if (path / ".git").exists())
    except OSError:
        return None
    for clone in directories:
        try:
            pkgbase = aur_pkgbase(clone)
            if pkgbase is None or pkgbase == snapshot.pkgbase:
                continue
            info = srcinfo(read_srcinfo(clone))
        except SnapshotError:
            unknown = True
            continue
        wanted = {_bare(value) for key, value in info if key.partition("_")[0] in DEPENDS}
        if match := wanted & names:
            found[pkgbase] = snapshot.pkgbase if snapshot.pkgbase in match else min(match)
    return None if unknown and not found else found


def _bare(dependency: str) -> str:
    """Drop the version from a dependency."""
    return re.split("[<>=]", dependency, maxsplit=1)[0]


def _added(
    check: Callable[[Snapshot], Iterator[Key]], old: Snapshot | None, new: Snapshot
) -> list[Key]:
    known = set(check(old)) if old else set[Key]()
    return [key for key in dict.fromkeys(check(new)) if key not in known]


def _merge(keys: list[Key]) -> Iterator[Finding]:
    """Make one finding for each code and file, however often it occurs."""
    grouped: dict[tuple[str, str | None], list[str]] = {}
    for code, path, evidence in keys:
        grouped.setdefault((code, path), []).append(evidence)
    for (code, path), items in grouped.items():
        level, explanation = RULES[code]
        lines = [_shorten(item) for item in items[:MAX_SHOWN]]
        if len(items) > MAX_SHOWN:
            lines.append(f"and {len(items) - MAX_SHOWN} more")
        name = path and visible_name(path)
        yield Finding("fact", level, code, name, "\n".join(lines), explanation)


def _shorten(text: str) -> str:
    """Cut a long line down to the part around its first odd character."""
    if len(text) <= MAX_LINE:
        return visible_name(text)
    odd = (i for i, c in enumerate(text) if c == "\0" or _is_invisible(c) or _is_invalid(c))
    start = max(0, next(odd, 0) - MAX_LINE // 2)
    end = start + MAX_LINE
    before, after = "..." if start else "", "..." if end < len(text) else ""
    return f"{before}{visible_name(text[start:end])}{after}"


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
        if any(_is_invisible(c) or unicodedata.category(c) == "Cc" for c in entry.path):
            yield "hidden-text", entry.path, "the file name"
        if any(map(_is_invalid, entry.path)):
            yield "invalid-utf8", entry.path, "the file name"
        if is_binary(entry, critical):
            continue
        for line in entry.data.decode("utf-8", "surrogateescape").split("\n"):
            if entry.path in critical:
                if "\0" in line:
                    yield "nul-byte", entry.path, line
                if any(map(_is_invalid, line)):
                    yield "invalid-utf8", entry.path, line
            if not line.isascii() and any(map(_is_invisible, line)):
                # Two codes, so that a file which starts to run is not already known.
                known = entry.path in critical
                yield "hidden-text" if known else "hidden-text-elsewhere", entry.path, line


def _is_invisible(char: str) -> bool:
    # U+FE0F only makes an emoji colourful.
    if char in " \ufe0f":
        return False
    return unicodedata.category(char) in {"Cf", "Zs", "Zl", "Zp"} or ord(char) in BLANK


def _is_invalid(char: str) -> bool:
    return "\udc80" <= char <= "\udcff"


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
    # A named script may be the PKGBUILD, or a file that Git does not track.
    named = install_names(snapshot.entries)
    others = critical_paths(snapshot.entries) - {"PKGBUILD", ".SRCINFO"}
    tracked = {entry.path for entry in snapshot.entries}
    for path in sorted(named | others):
        yield "install-script-added", path, "" if path in tracked else "Git does not track it"


def _origins(snapshot: Snapshot) -> Iterator[Key]:
    for source in _sources(snapshot.entries):
        yield "source-origin-added", ".SRCINFO", _origin(source.url)


def _skipped(snapshot: Snapshot) -> Iterator[Key]:
    for source in _sources(snapshot.entries):
        if not (source.checked or source.name.endswith(SIGNATURES) or VCS.match(source.url)):
            # Without the version, or every update would repeat it.
            name = re.sub(r"[0-9a-f]{7,}|\d+", "*", source.name)
            yield "checksum-skipped", ".SRCINFO", f"{name} from {_origin(source.url)}"


class _Source(NamedTuple):
    name: str
    url: str
    checked: bool


def _sources(entries: tuple[Entry, ...]) -> Iterator[_Source]:
    """Return each download in .SRCINFO, read the way makepkg does."""
    arrays: dict[str, list[str]] = {}
    for key, value in srcinfo(entries):
        arrays.setdefault(key, []).append(value)
    for key, values in arrays.items():
        kind, underscore, arch = key.partition("_")
        if kind != "source":
            continue
        sums = [arrays.get(f"{name}sums{underscore}{arch}", []) for name in SUMS]
        for index, value in enumerate(values):
            # The same tests as get_protocol() and get_filename() in makepkg.
            if "://" not in value and "lp:" not in value:
                continue
            name, renamed, url = value.partition("::")
            if not renamed or ("://" not in url and "lp:" not in url):
                name, url = value.rpartition("/")[2], value
            if url.partition("://")[0].partition("+")[0] != "local":
                checked = any(s[index : index + 1] not in ([], ["SKIP"]) for s in sums)
                yield _Source(name, url, checked)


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
        if owner.lower() in NOT_OWNERS:
            return source
        origin = f"{host}/{owner.lower()}"
    return origin if scheme in SECURE else f"{scheme}://{origin}"
