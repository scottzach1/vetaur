"""Fetches the source that a package builds, and finds what changed in it.

Everything stays inside a bare Git repository. Nothing is checked out or run.
"""

import compression.zstd
import contextlib
import hashlib
import http.client
import lzma
import os
import re
import resource
import stat
import subprocess
import tarfile
import time
import urllib.request
import zipfile
import zlib
from collections import Counter
from collections.abc import Collection, Container, Generator, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path, PurePosixPath
from typing import IO, NamedTuple
from urllib.parse import unquote

from vetaur.facts import Source, sources
from vetaur.model import Entry, NotReviewedError
from vetaur.package import GIT, GIT_ENV
from vetaur.text import decode, is_invalid, visible_name

FETCH_TIME, GIT_TIME, READ_TIME = 600, 60, 30
MAX_REPOSITORY = 2 * 1024**3
MAX_ARCHIVE = 512 * 1024**2
MAX_UNPACKED = 2 * 1024**3
MAX_MEMBERS = 200_000
MAX_KEPT = 200  # Files that only an archive has, or has in another version.
MAX_FILE = 1024**2  # A larger file is only described.
MAX_MEMORY = 4 * 1024**3
LINK, MODULE = "120000", "160000"  # Modes in Git.

# Only HTTPS, also after a redirect. No password, and no helper programs.
REMOTE = (
    *("-c", "protocol.allow=never", "-c", "protocol.https.allow=always"),
    *("-c", "credential.helper=", "-c", "core.askPass=", "-c", "gc.auto=0"),
    *("-c", "maintenance.auto=false"),
)
REPOSITORY = re.compile(r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?::\d+)?(?:/[A-Za-z0-9._~+-]+)+/?")
REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+/@~=-]*")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
KINDS = r"\.(?:tar\.\w+|t[gx]z|tbz2?|tzst|tar|zip|crate)"
# Where forges serve the files of a version, and which part names the version.
ARCHIVES = (
    re.compile(
        rf"(https://github\.com/[^/]+/[^/]+)/archive/(refs/(?:tags|heads)/.+|[^/]+?){KINDS}"
    ),
    re.compile(rf"(https://github\.com/[^/]+/[^/]+)/archive/([^/]+)/[^/]+{KINDS}"),
    re.compile(r"https://codeload\.(github\.com/[^/]+/[^/]+)/(?:tar\.gz|zip)/(.+)"),
    re.compile(rf"(https://codeberg\.org/[^/]+/[^/]+)/archive/(.+?){KINDS}"),
    re.compile(rf"(https://gitlab\.[^/]+/.+?)/-/archive/([^/]+)/[^/]+{KINDS}"),
)
RELEASES = (
    re.compile(r"(https://(?:github\.com|codeberg\.org)/[^/]+/[^/]+)/releases/download/([^/]+)/.+"),
)
RAW = re.compile(r"https://raw\.(github)usercontent\.com/([^/]+/[^/]+)/(?:refs/tags/)?([^/]+)/.+")
SUMS = {"b2": "blake2b", "sha512": "sha512", "sha384": "sha384", "sha256": "sha256"}
SIGNATURES = (".sig", ".asc", ".sign")

# What to read first. An update is often too large to read all of it.
FIRST = (
    re.compile(
        r"(^|/)(configure[^/]*|cmakelists\.txt|(gnu)?makefile[^/]*|meson[^/]*|build\.rs|setup\.(py|cfg)"
        r"|pyproject\.toml|package\.json|cargo\.toml|go\.mod|justfile|autogen[^/]*|bootstrap[^/]*"
        r"|\.gitattributes|\.gitmodules|build(\.bazel)?|pkgbuild)$"
        r"|\.(sh|bash|m4|ac|am|mk|cmake|gradle|kts|install|hook|service|in)$|(^|/)\.cargo/"
    ),
    None,  # Everything else, which is mostly code.
    re.compile(r"(^|/)(tests?|testdata|examples?|benches|benchmarks?)/|_test\.\w+$|\.test\.\w+$"),
    re.compile(
        r"(^|/)(cargo\.lock|go\.sum|[^/]*lock\.(json|yaml)|yarn\.lock|poetry\.lock|uv\.lock)$"
    ),
    re.compile(
        r"\.(md|rst|txt|po|pot|svg|png|jpe?g|gif|webp|ico|woff2?|ttf|otf|css|scss|adoc|html|1)$"
        r"|(^|/)(docs?|po|locales?|translations?|i18n|\.github)/"
    ),
)
# A download with one of these at its top is there to be built.
BUILD = re.compile(
    r"([^/]+/)?(configure|cmakelists\.txt|(gnu)?makefile|meson\.build|build\.rs|setup\.py"
    r"|pyproject\.toml|package\.json|cargo\.toml|go\.mod|justfile|autogen\.sh)"
)

# What Git may write for `$Format:...$`. These depend on where the archive is made. They
# never give back what they matched, so that no text can make this slow.
REFS = rb"(?:tag: )?[\w./+@=-]++"
NAMES = rb"(?:HEAD -> )?" + REFS + rb"(?:, " + REFS + rb")*+"
HASH = rb"[0-9a-f]{4,64}+"
FILLED = {
    "%d": rb"(?: \(" + NAMES + rb"\))?+",
    "%D": rb"(?:" + NAMES + rb")?+",
    **dict.fromkeys(("%h", "%t"), HASH),
    "%p": rb"(?:" + HASH + rb"(?: " + HASH + rb")*+)?+",
    "%(describe": rb"[\w./+@=-]*+",
}
# These are the same everywhere. Others are not known here, and some would start programs.
EXACT = ("%H", "%T", "%P", "%s", *(f"%{who}{what}" for who in "ac" for what in "nedDiIst"))
PLACEHOLDER = re.compile(r"(%\(describe[^)]*\)|%[ac]?[A-Za-z])")
MAX_FILLED = 100


class UpstreamError(NotReviewedError):
    """The source could not be fetched or read."""


class Upstream(NamedTuple):
    """A repository, and which version of it a package uses."""

    url: str
    ref: str  # A commit, a full ref, a name that may be a tag or branch, or "HEAD".
    archive: Source | None = None

    @property
    def moves(self) -> bool:
        """Tell whether this stands for whatever is newest when the package is built."""
        return self.ref == "HEAD" or self.ref.startswith("refs/heads/")


class Change(NamedTuple):
    path: str
    status: str  # A, M, D, R, C or T, as Git has them, or X for what only an archive has.
    old: str  # Blobs. Only zeros if there is none.
    new: str
    before: str  # Its path in the old version.
    mode_old: str = "100644"
    mode_new: str = "100644"

    @property
    def module(self) -> bool:
        """Tell whether it is another repository, of which only the commit is known."""
        return self.mode_new == MODULE or (self.mode_old == MODULE and self.status == "D")

    @property
    def is_other_kind(self) -> bool:
        """Tell whether old content is now used in another way, so all of it matters."""
        moved = self.before != self.path and rank(self.path) < rank(self.before)
        return self.status != "A" and (moved or (self.mode_old == LINK) != (self.mode_new == LINK))


class Commit(NamedTuple):
    id: str
    name: str
    email: str
    time: str
    subject: str


@dataclass(frozen=True)
class Archive:
    """How a download differs from the version it is said to be."""

    checksum: bool | None  # None if the package does not give one.
    is_source: bool  # Not a program that was built elsewhere, which is not compared.
    same: int = 0
    changes: tuple[Change, ...] = ()
    missing: tuple[str, ...] = ()
    left_out: int = 0  # Differences beyond MAX_KEPT.


@dataclass
class Repository:
    """A bare clone in the cache."""

    path: Path
    tree: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    nothing: str = ""

    def git(self, *args: str, timeout: int = GIT_TIME, data: bytes = b"") -> bytes:
        return git(["--git-dir", str(self.path), *args], timeout, data)

    def files(self, commit: str) -> dict[str, tuple[str, str]]:
        """Return the mode and blob of each path in a commit."""
        if commit not in self.tree:
            listing = self.git("ls-tree", "-r", "-z", commit).split(b"\0")[:-1]
            pairs = (record.partition(b"\t") for record in listing)
            self.tree[commit] = {
                os.fsdecode(path): (meta.split()[0].decode(), meta.split()[2].decode())
                for meta, _, path in pairs
            }
        return self.tree[commit]

    def blobs(self, ids: Iterable[str]) -> dict[str, bytes | None]:
        """Read many files at once. None stands for one that is too large."""
        wanted = [i for i in dict.fromkeys(ids) if i.strip("0")]
        listing = self.git("cat-file", "--batch-check", data="\n".join(wanted).encode())
        sizes = [line.split() for line in listing.split(b"\n")[:-1]]
        result: dict[str, bytes | None] = {}
        small: list[str] = []
        for name, *kind in sizes:
            if len(kind) == 2 and kind[0] == b"blob":
                result[name.decode()] = None
                if int(kind[1]) <= MAX_FILE:
                    small.append(name.decode())
        for part in batched(small, 200, strict=False):
            output = self.git("cat-file", "--batch", data="\n".join(part).encode())
            at = 0
            for name in part:
                end = output.index(b"\n", at)
                size = int(output[at:end].split()[2])
                result[name] = output[end + 1 : end + 1 + size]
                at = end + 1 + size + 1
        return result

    def unreadable(self, ids: Iterable[str]) -> set[str]:
        """Return which files are binary or too large."""
        result: set[str] = set()
        for part in batched(dict.fromkeys(ids), 100, strict=False):
            data = self.blobs(part)
            result |= {blob for blob, text in data.items() if text is None or is_binary(text)}
        return result

    def diff(self, change: Change) -> tuple[str, bool]:
        """Compare two files, and say whether the result shows everything that is new.

        The source's own attributes cannot hide anything from this.
        """
        head = ""
        if change.before != change.path:
            head += f"renamed from {visible_name(change.before)}\n"
        if change.status not in "AD" and change.mode_old != change.mode_new:
            head += f"mode {change.mode_old} -> {change.mode_new}\n"
        elif change.status == "A" and change.mode_new == LINK:
            head += "a symbolic link to:\n"
        if change.module:
            text = f"another repository, which was not reviewed: {change.old} -> {change.new}\n"
            return head + text, False
        data = self.blobs([change.old, change.new])
        texts = {k for k, v in data.items() if v is not None and not is_binary(v)}
        for word, blob in (("old", change.old), ("new", change.new)):
            if blob in data and blob not in texts:
                head += f"{word}: {_describe(data[blob])}\n"
        if change.new in data and change.new not in texts:
            return head, False
        old = change.old if change.old in texts and not change.is_other_kind else self.empty()
        new = change.new if change.new in texts else self.empty()
        output = self.git(
            *("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text", old, new)
        )
        # Git's own header only has the blobs.
        at = output.find(b"\n@@") + 1
        return head + (decode(output[at:]) if at else ""), True

    def empty(self) -> str:
        if not self.nothing:
            self.nothing = self.git("hash-object", "-w", "--stdin").decode().strip()
        return self.nothing

    def changes(self, old: str | None, new: str) -> list[Change]:
        """List what differs between two commits, or every file without an old one."""
        base = old or self.git("hash-object", "-w", "-t", "tree", "--stdin").decode().strip()
        fields = iter(
            self.git(
                *("diff-tree", "-r", "-z", "-M", "--no-abbrev", "--raw", "--no-commit-id"),
                *(base, new),
            ).split(b"\0")[:-1]
        )
        result: list[Change] = []
        for meta in fields:
            mode_old, mode_new, blob_old, blob_new, status = meta.decode().lstrip(":").split()
            before = path = os.fsdecode(next(fields))
            if status[0] in "RC":
                path = os.fsdecode(next(fields))
            change = Change(path, status[0], blob_old, blob_new, before, mode_old, mode_new)
            result.append(change)
        return result

    def commits(self, old: str | None, new: str, *, limit: int = 1000) -> list[Commit]:
        form = "--format=%H%x00%an%x00%ae%x00%cI%x00%s%x00"
        span = [f"^{old}"] if old else []
        output = self.git("log", f"-n{limit}", form, "--no-show-signature", new, *span, "--")
        fields = [decode(f).strip("\n") for f in output.split(b"\0")[:-1]]
        return [Commit(*fields[i : i + 5]) for i in range(0, len(fields) - 4, 5)]

    def newcomers(self, old: str, new: str) -> list[str]:
        """Return who has commits in the new part, but none before it."""
        emails = self.git("log", "--format=%ae", old, "--", timeout=FETCH_TIME)
        known = set(emails.split(b"\n"))
        people = {c.email: c.name for c in self.commits(old, new, limit=100_000)}
        return [
            f"{visible_name(name)} <{visible_name(email)}>"
            for email, name in people.items()
            if os.fsencode(email) not in known
        ]

    def has(self, commit: str) -> bool:
        try:
            self.git("cat-file", "-e", f"{commit}^{{commit}}")
        except UpstreamError:
            return False
        return True

    def is_ancestor(self, old: str, new: str) -> bool:
        try:
            self.git("merge-base", "--is-ancestor", old, new)
        except UpstreamError:
            return False
        return True

    def resolve(self, name: str) -> str:
        return self.git("rev-parse", "--verify", f"{name}^{{commit}}").decode().strip()


def find(entries: tuple[Entry, ...]) -> tuple[list[Upstream], list[str]]:
    """Return the sources that can be reviewed, and the addresses of all others."""
    found: dict[tuple[str, str, str], Upstream] = {}
    others: list[str] = []
    used = [s for s in sources(entries) if s.arch in ("", os.uname().machine)]
    files = {(source.name, source.url) for source in used}
    for source in used:
        end = next((s for s in SIGNATURES if source.url.endswith(s)), "")
        if end and source.name.endswith(end):
            signed = (source.name.removesuffix(end), source.url.removesuffix(end))
            if signed in files:
                continue  # makepkg only checks with it.
        one = None if end else parse(source)
        if one is None:
            others.append(visible_name(source.url))
        else:
            found[one.url, one.ref, one.archive.url if one.archive else ""] = one
    return list(found.values()), others


def rank(path: str) -> int:
    """Say how early to look at a file. Lower is earlier."""
    return next((i for i, p in enumerate(FIRST) if p and p.search(path.lower())), 1)


def parse(source: Source) -> Upstream | None:
    """Read a source the way makepkg does, and return its repository."""
    url = source.url
    if url.startswith("git+"):
        address, _, fragment = url.removeprefix("git+").partition("#")
        address, fragment = address.partition("?")[0], fragment.partition("?")[0]
        kind, _, value = fragment.partition("=")
        prefix = {"tag": "refs/tags/", "branch": "refs/heads/", "commit": ""}.get(kind)
        if fragment and (prefix is None or not value):
            return None
        return _upstream(address, f"{prefix}{value}" if fragment else "HEAD", None)
    url = url.partition("#")[0]
    for pattern in (*ARCHIVES, *RELEASES):
        if match := pattern.fullmatch(url):
            base, ref = match[1], unquote(match[2])
            base = base if base.startswith("https://") else f"https://{base}"
            return _upstream(base, f"refs/tags/{ref}" if pattern in RELEASES else ref, source)
    if match := RAW.fullmatch(url):
        return _upstream(f"https://{match[1]}.com/{match[2]}", unquote(match[3]), None)
    return None


def _upstream(url: str, ref: str, archive: Source | None) -> Upstream | None:
    url = url.removesuffix("/").removesuffix(".git")
    if not REPOSITORY.fullmatch(url) or not REF.fullmatch(ref) or ".." in f"{url}{ref}":
        return None
    return Upstream(url, ref, archive)


def fetch(upstream: Upstream, cache: Path, *more: str) -> tuple[Repository, dict[str, str]]:
    """Fetch versions with all of their history. Return the commit of each that exists."""
    name = hashlib.sha256(upstream.url.encode()).hexdigest()[:32]
    repository = Repository(cache / f"{name}.git")
    try:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        raise UpstreamError(f"cannot use {cache}: {error.strerror}") from error
    if not (repository.path / "HEAD").exists():
        git(["init", "--quiet", "--bare", "--template=", str(repository.path)], GIT_TIME)
    listed = git([*REMOTE, "ls-remote", "--", upstream.url], FETCH_TIME)
    remote = {
        decode(ref): commit.decode()
        for commit, _, ref in (line.partition(b"\t") for line in listed.split(b"\n")[:-1])
    }
    commits: dict[str, str] = {}
    for ref in dict.fromkeys((upstream.ref, *more)):
        options = (ref, f"refs/tags/{ref}", f"refs/heads/{ref}")
        full = next((r for r in options if r in remote), None)
        # Only this program names what is on the right, so a ref cannot replace another.
        target = f"refs/vetaur/{hashlib.sha256(ref.encode()).hexdigest()[:16]}"
        if full is None and not COMMIT.fullmatch(ref):
            # It may have been deleted since an earlier deep review.
            if ref != upstream.ref and repository.has(target):
                commits[ref] = repository.resolve(target)
            continue
        try:
            git(
                [
                    *("--git-dir", str(repository.path), *REMOTE, "fetch", "--quiet"),
                    *("--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--force"),
                    *("--", upstream.url, f"{full or ref}:{target}"),
                ],
                FETCH_TIME,
            )
        except UpstreamError:
            # Not every server gives out a commit by its name.
            if full or not repository.has(ref):
                if ref == upstream.ref:
                    raise
                continue
            commits[ref] = ref
            continue
        commits[ref] = repository.resolve(target)
    if upstream.ref not in commits:
        raise UpstreamError(f"{upstream.url} has no version {upstream.ref}")
    return repository, commits


def compare(source: Source, repository: Repository, commit: str, work: Path) -> Archive:
    """Download an archive, and compare it with a commit."""
    if _is_release(source) and not re.search(rf"{KINDS}$", source.url.partition("#")[0]):
        return Archive(None, is_source=False)  # Such as an AppImage.
    path = work / "archive"
    checksum = _download(source, path)
    known = {p: f for p, f in repository.files(commit).items() if f[0] != MODULE}
    same = left_out = 0
    changes: list[Change] = []
    try:
        # As when it is unpacked, the last of two files with the same name counts.
        members = {name: (link, blob) for name, link, blob in _hashed(path)}
        names = _strip(members, known)
        if not _is_source(source, set(names.values()), known):
            return Archive(checksum, is_source=False)
        odd: dict[str, str] = {}
        # Every archive here comes from a forge that uses the older of Git's two hashes.
        for inside, (link, blob) in members.items():
            mode, expected = known.get(names[inside], ("", ""))
            if expected == blob and (mode == LINK) == link:
                same += 1
            else:
                odd[inside] = names[inside]
        first = sorted(odd, key=lambda inside: (rank(odd[inside]), inside))[:MAX_KEPT]
        left_out = len(odd) - len(first)
        for inside, link, data in _contents(path, first):
            name = odd[inside]
            mode, expected = known.get(name, ("000000", "0" * 40))
            if name in known and not link and _is_converted(repository, commit, name, data):
                same += 1
                continue
            blob = repository.git("hash-object", "-w", "--stdin", data=data).decode().strip()
            now = LINK if link else "100644" if mode in (LINK, "000000") else mode
            changes.append(Change(name, "X", expected, blob, name, mode, now))
    except ARCHIVE_ERRORS as error:
        reason = visible_name(str(error))
        raise UpstreamError(f"cannot read {visible_name(source.name)}: {reason}") from error
    finally:
        path.unlink(missing_ok=True)
    missing = tuple(sorted(known.keys() - set(names.values())))
    return Archive(checksum, True, same, tuple(changes), missing, left_out)


ARCHIVE_ERRORS = (
    *(tarfile.TarError, zipfile.BadZipFile, zlib.error, lzma.LZMAError, compression.zstd.ZstdError),
    *(OSError, EOFError, KeyError, ValueError, RuntimeError),
)


def _strip(members: Iterable[str], known: Container[str]) -> dict[str, str]:
    """Return each file's path in the source, without the directory that holds it all.

    A file outside of that directory keeps its place, so it cannot stand in for one inside.
    """
    fits = Counter(n.partition("/")[0] for n in members if n.partition("/")[2] in known)
    tops = {name.partition("/")[0] for name in members if "/" in name}
    top = max(sorted(tops), key=lambda t: fits[t], default="")
    direct = sum(name in known for name in members)
    if direct >= fits[top] and (direct or len(tops) != 1):
        return {name: name for name in members}
    inside = f"{top}/"
    return {n: n.removeprefix(inside) if n.startswith(inside) else f"../{n}" for n in members}


def _is_release(source: Source) -> bool:
    return any(pattern.fullmatch(source.url.partition("#")[0]) for pattern in RELEASES)


def _is_source(source: Source, names: set[str], known: Collection[str]) -> bool:
    """Tell source from a program that was built elsewhere. In doubt it is source.

    Only a release can have other files than those that the forge packs up itself.
    """
    if not _is_release(source):
        return True
    shared = sum(name in known for name in names)
    return shared * 10 >= len(known) or any(BUILD.fullmatch(name.lower()) for name in names)


def _is_converted(repository: Repository, commit: str, name: str, data: bytes) -> bool:
    """Tell whether only that differs which Git itself changes when it makes an archive."""
    source = ("check-attr", "-z", f"--source={commit}", "export-subst", "eol", "--", name)
    fields = repository.git(*source).split(b"\0")
    blob = repository.files(commit)[name][1]
    text = repository.blobs([blob])[blob] or b""
    if fields[5:6] == [b"crlf"] and data.count(b"\n") == data.count(b"\r\n"):
        data, text = data.replace(b"\r\n", b"\n"), text.replace(b"\r\n", b"\n")
        if data == text:
            return True
    return fields[2:3] == [b"set"] and _is_filled_in(repository, commit, text, data)


def _is_filled_in(repository: Repository, commit: str, text: bytes, data: bytes) -> bool:
    """Tell whether only `$Format:...$` differs."""
    parts = re.split(rb"\$Format:([^$\n]*)\$", text)
    if not 1 < len(parts) <= 2 * MAX_FILLED + 1:
        return False
    form = f"--format=tformat:{'%x00'.join(EXACT)}"
    values = repository.git("log", "-n1", "--no-color", form, commit, "--").removesuffix(b"\n")
    exact: dict[str, bytes] = dict(zip(EXACT, values.split(b"\0"), strict=True))
    pattern = b""
    for index, part in enumerate(parts):
        if index % 2 == 0:
            pattern += re.escape(part)
            continue
        for place, piece in enumerate(PLACEHOLDER.split(os.fsdecode(part))):
            if place % 2 == 0:
                if "%" in piece:
                    return False
                pattern += re.escape(os.fsencode(piece))
            elif piece in exact:
                pattern += re.escape(exact[piece])
            elif (kind := "%(describe" if piece.startswith("%(") else piece) in FILLED:
                # Git fills in only the first %(describe) of an archive.
                kept = re.escape(os.fsencode(piece)) + b"|" if kind == "%(describe" else b""
                pattern += b"(?:" + kept + FILLED[kind] + b")"
            else:
                return False
    return re.fullmatch(pattern, data) is not None


def _opener() -> urllib.request.OpenerDirector:
    """Return what downloads. It knows only HTTPS, so a redirect cannot leave that."""
    opener = urllib.request.OpenerDirector()
    proxy = urllib.request.getproxies().get("https")
    for handler in (
        urllib.request.ProxyHandler({"https": proxy} if proxy else {}),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _download(source: Source, path: Path) -> bool | None:
    """Save a file, and say whether it is the one that the package names."""
    kind = next((k for k in SUMS if k in source.sums), None)
    result = hashlib.new(SUMS[kind]) if kind else None
    left, end = MAX_ARCHIVE, time.monotonic() + FETCH_TIME
    try:
        with _opener().open(source.url, timeout=READ_TIME) as reply, path.open("wb") as out:
            while data := reply.read1(1024**2):
                left -= len(data)
                if left < 0:
                    raise UpstreamError(f"{visible_name(source.name)} is too large to review")
                if time.monotonic() > end:
                    raise UpstreamError(f"the download took longer than {FETCH_TIME} seconds")
                out.write(data)
                if result:
                    result.update(data)
            if reply.length:
                raise UpstreamError("the download ended too early")
    except (OSError, http.client.HTTPException, ValueError) as error:
        name = visible_name(source.name)
        raise UpstreamError(f"cannot download {name}: {visible_name(str(error))}") from error
    return result.hexdigest() == source.sums[kind].lower() if result and kind else None


def _members(path: Path) -> Iterator[tuple[str, bool, int, IO[bytes] | bytes]]:
    """Read each file of an archive in turn, and say if it is a link. Nothing is unpacked."""
    left, count, end = MAX_UNPACKED, 0, time.monotonic() + FETCH_TIME

    def take(size: int) -> None:
        nonlocal left, count
        left, count = left - size, count + 1
        if left < 0 or count > MAX_MEMBERS:
            raise ValueError("it is too large when unpacked")
        if time.monotonic() > end:
            raise ValueError("it takes too long to unpack")

    with path.open("rb") as start:
        # Not by its end, as a tar file can have a zip file there.
        is_zip = start.read(4) in (b"PK\3\4", b"PK\5\6")
    if is_zip:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                take(info.file_size)
                if not info.is_dir():
                    link = stat.S_ISLNK(info.external_attr >> 16)
                    with archive.open(info) as file:
                        yield _name(info.filename), link, info.file_size, file
        return
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            take(member.size)
            if member.issym():
                target = os.fsencode(member.linkname)
                yield _name(member.name), True, len(target), target
            elif member.isreg() and (file := archive.extractfile(member)):
                yield _name(member.name), False, member.size, file
            elif member.islnk() and (file := archive.extractfile(member)):
                data = file.read(MAX_FILE + 1)
                take(len(data))
                yield _name(member.name), False, len(data), data
        # Python also stops at a damaged header, and other programs may read on.
        if archive.fileobj:
            archive.fileobj.seek(archive.offset)
            if archive.fileobj.read(tarfile.BLOCKSIZE).strip(b"\0"):
                raise ValueError("it is damaged")


def _hashed(path: Path) -> Iterator[tuple[str, bool, str]]:
    """Return the name that Git would give each file's content."""
    for name, link, size, file in _members(path):
        result = hashlib.sha1(b"blob %d\0" % size, usedforsecurity=False)
        if isinstance(file, bytes):
            result.update(file)
        else:
            while data := file.read(1024**2):
                result.update(data)
        yield name, link, result.hexdigest()


def _contents(path: Path, wanted: Iterable[str]) -> Iterator[tuple[str, bool, bytes]]:
    """Read some files, each as the last one with its name in the archive."""
    result: dict[str, tuple[bool, bytes]] = {}
    wanted = set(wanted)
    for name, link, _, file in _members(path):
        if name in wanted:
            # One byte more shows that it is too large, and it is then only described.
            data = file if isinstance(file, bytes) else file.read(MAX_FILE + 1)
            result[name] = (link, data)
    for name, (link, data) in result.items():
        yield name, link, data


def _name(name: str) -> str:
    return str(PurePosixPath(name))


def is_binary(data: bytes) -> bool:
    """Decide as for a package's own files: a stray byte must not hide a script."""
    text = decode(data)
    return sum(c == "\0" or is_invalid(c) for c in text) * 10 > len(data)


def _describe(data: bytes | None) -> str:
    if data is None:
        return f"over {MAX_FILE} bytes, not shown"
    return f"binary, {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}"


@contextlib.contextmanager
def limited_memory() -> Generator[None]:
    """Fail instead of filling the memory with what a source has made too large."""
    before = resource.getrlimit(resource.RLIMIT_DATA)
    low = min(n for n in (MAX_MEMORY, *before) if n != resource.RLIM_INFINITY)
    resource.setrlimit(resource.RLIMIT_DATA, (low, before[1]))
    try:
        yield
    except MemoryError as error:
        raise UpstreamError("the source needs too much memory") from error
    finally:
        resource.setrlimit(resource.RLIMIT_DATA, before)


def git(args: list[str], timeout: int, data: bytes = b"") -> bytes:
    """Run Git, which may write no file larger than MAX_REPOSITORY."""
    command = ["/usr/bin/prlimit", f"--fsize={MAX_REPOSITORY}", *GIT, *args]
    # The attributes of the source could turn off its own diffs.
    env = {**GIT_ENV, "GIT_ATTR_NOSYSTEM": "1", "HOME": "/nonexistent"}
    keep = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
    env |= {name: os.environ[name] for name in keep if name in os.environ}
    what = next((a for a in args if a in {"init", "ls-remote", "fetch"}), "read")
    process = None
    try:
        process = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        output, errors = process.communicate(data, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise UpstreamError(f"git {what} took longer than {timeout} seconds") from error
    except OSError as error:
        raise UpstreamError(f"cannot run git: {error.strerror}") from error
    finally:
        # Also on Ctrl-C. Git leaves its HTTPS program behind.
        if process:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, 9)
            process.wait()
    if process.returncode:
        reason = visible_name(decode(errors.strip()[-300:])) or f"exit code {process.returncode}"
        raise UpstreamError(f"git {what} failed: {reason}")
    return output
