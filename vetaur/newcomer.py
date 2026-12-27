"""Helps the user decide about a package that is new here.

This is only shown. It is not a fact and Claude is not told, because a hijacked
package can look just as good, and packages can claim anything about each other.
"""

import re
from datetime import UTC, datetime
from pathlib import Path

from vetaur import aur
from vetaur.model import Snapshot, SnapshotError
from vetaur.package import PKGBASE, aur_pkgbase, read_srcinfo, srcinfo

DEPENDS = {"depends", "makedepends", "checkdepends"}
MAX_SHOWN = 5


def describe(snapshot: Snapshot, info: aur.Info | None, clones: Path | None) -> tuple[str, ...]:
    """Say why the package may be here, if `clones` is paru's cache, and who keeps it."""
    lines: list[str] = []
    if clones:
        needed = _needed_by(snapshot, clones)
        if needed is not None:
            lines.append(_why_here(needed, snapshot.pkgbase))
    if info:
        lines.append(_standing(info))
    return tuple(lines)


def _needed_by(snapshot: Snapshot, clones: Path) -> dict[str, str] | None:
    """Return which other AUR clones list this package as a dependency, and as what.

    paru fetches everything before it builds, so this explains a dependency.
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
    return re.split("[<>=]", dependency, maxsplit=1)[0]  # ty: ignore[unsound-return]


def _why_here(needed: dict[str, str], pkgbase: str) -> str:
    if not needed:
        return "No other package in paru's cache lists it, so it is probably one you asked for."
    names = [clone if name == pkgbase else f"{clone} (as {name})" for clone, name in needed.items()]
    more = f" and {len(names) - MAX_SHOWN} more" if len(names) > MAX_SHOWN else ""
    return f"In paru's cache, these list it as a dependency: {', '.join(names[:MAX_SHOWN])}{more}"


def _standing(info: aur.Info) -> str:
    parts = [f"maintained by {', '.join(info.maintainers) or 'nobody'}"]
    if info.submitted is not None:
        parts.append(f"first submitted {datetime.fromtimestamp(info.submitted, UTC).date()}")
    if info.modified is not None:
        parts.append(f"last updated {datetime.fromtimestamp(info.modified, UTC).date()}")
    if info.votes is not None:
        parts.append(f"{info.votes} votes")
    return f"On the AUR: {', '.join(parts)}"
