"""Looks up a package on the AUR."""

import http.client
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple, cast

from vetaur.model import as_list, as_str, load_json
from vetaur.package import PKGBASE

RPC = "https://aur.archlinux.org/rpc/v5/info"
TIMEOUT = 10
MAX_REPLY = 1024 * 1024
MAX_NAMES = 20
USERNAME = re.compile(r"[A-Za-z0-9]+[._-]?[A-Za-z0-9]+")


class Info(NamedTuple):
    """An orphaned package has no maintainers. The rest is only shown, so it may be missing."""

    maintainers: tuple[str, ...]
    votes: int | None = None
    submitted: int | None = None
    modified: int | None = None


def lookup(pkgbase: str, pkgnames: list[str]) -> Info | None:
    """Return what the AUR says about a package, or None if that is unknown.

    The AUR can only be asked about package names,
    which come from the package itself, so the reply must name the same pkgbase.
    """
    names = [n for n in dict.fromkeys([pkgbase, *pkgnames]) if PKGBASE.fullmatch(n)]
    query = urllib.parse.urlencode([("arg[]", name) for name in names[:MAX_NAMES]])
    try:
        with urllib.request.urlopen(f"{RPC}?{query}", timeout=TIMEOUT) as reply:  # noqa: S310
            data = reply.read(MAX_REPLY + 1)
        if len(data) > MAX_REPLY:
            return None
        return _parse(data, pkgbase)
    except urllib.error.HTTPError as error:
        error.close()
    except OSError, http.client.HTTPException, ValueError:
        pass
    return None


def _parse(data: bytes, pkgbase: str) -> Info | None:
    for raw in as_list(_object(load_json(data)).get("results")):
        result = _object(raw)
        if result.get("PackageBase") != pkgbase:
            continue
        # Null for an orphan. Missing would be an error, which 0 becomes below.
        maintainer = result.get("Maintainer", 0)
        people = [] if maintainer is None else [maintainer]
        if (others := result.get("CoMaintainers")) is not None:
            people += as_list(others)
        names = {as_str(name) for name in people}
        if not all(USERNAME.fullmatch(name) for name in names):
            raise ValueError("unexpected username")
        return Info(
            tuple(sorted(names)),
            _number(result.get("NumVotes")),
            _number(result.get("FirstSubmitted")),
            _number(result.get("LastModified")),
        )
    return None


def _number(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**32 else None


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return cast("dict[str, object]", value)
