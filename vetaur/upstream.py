"""Fetches the source that a package builds, and finds what changed in it.

Everything stays inside a bare Git repository. Nothing is checked out or run.
"""

import contextlib
import hashlib
import http.client
import os
import re
import subprocess
import tarfile
import urllib.request
import zipfile
from collections.abc import Iterable, Iterator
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

# Only HTTPS, also after a redirect. No password, and no helper programs.
REMOTE = (
    *("-c", "protocol.allow=never", "-c", "protocol.https.allow=always"),
    *("-c", "credential.helper=", "-c", "core.askPass=", "-c", "gc.auto=0"),
    *("-c", "maintenance.auto=false"),
)
REPOSITORY = re.compile(r"https://[A-Za-z0-9][A-Za-z0-9.-]*(?::\d+)?(?:/[A-Za-z0-9._~+-]+)+/?")
REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+/@~=-]*")
COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
KINDS = r"\.(?:tar\.\w+|tgz|tar|zip)"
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
    module: bool = False  # Another repository, of which only the commit is known.


class Commit(NamedTuple):
    id: str
    name: str
    email: str
    time: str
    subject: str


@dataclass(frozen=True)
class Archive:
    """How a download differs from the version it is said to be."""

    same: int
    added: dict[str, str]  # Paths to blobs.
    changed: dict[str, str]
    missing: int
    left_out: int  # Differences beyond MAX_KEPT.
    checksum: bool | None  # None if the package does not give one.

    @property
    def is_source(self) -> bool:
        """Tell sources from built programs, which have nothing in common with them."""
        return self.same * 2 >= self.same + len(self.changed) + self.missing


@dataclass
class Repository:
    """A bare clone in the cache."""

    path: Path
    tree: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)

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

    def diff(self, change: Change) -> str:
        """Compare two blobs. The source's own attributes cannot hide anything from this."""
        data = self.blobs([change.old, change.new])
        texts = {k: v for k, v in data.items() if v is not None and not is_binary(v)}
        if len(texts) < len(data):
            return "".join(
                f"{word}: {_describe(data[blob])}\n"
                for word, blob in (("old", change.old), ("new", change.new))
                if blob in data
            )
        old, new = (blob if blob in texts else self.empty() for blob in (change.old, change.new))
        output = self.git(
            *("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--text", old, new)
        )
        # Git's own header only has the blobs.
        return decode(output[max(output.find(b"\n@@") + 1, 0) :])

    def empty(self) -> str:
        return self.git("hash-object", "-w", "--stdin").decode().strip()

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
            modes_old, mode_new, blob_old, blob_new, status = meta.decode().lstrip(":").split()
            before = path = os.fsdecode(next(fields))
            if status[0] in "RC":
                path = os.fsdecode(next(fields))
            module = "160000" in (modes_old, mode_new)
            result.append(Change(path, status[0], blob_old, blob_new, before, module))
        return result

    def commits(self, old: str | None, new: str, *, limit: int = 1000) -> list[Commit]:
        form = "--format=%H%x00%an%x00%ae%x00%cI%x00%s%x00"
        span = [f"^{old}"] if old else []
        output = self.git("log", f"-n{limit}", form, "--no-show-signature", new, *span, "--")
        fields = [decode(f).strip("\n") for f in output.split(b"\0")[:-1]]
        return [Commit(*fields[i : i + 5]) for i in range(0, len(fields) - 4, 5)]

    def newcomers(self, old: str, new: str) -> list[str]:
        """Return who has commits in the new part, but none before it."""
        known = set(self.git("log", "--format=%ae", old, "--").split(b"\n"))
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
    found: dict[str, Upstream] = {}
    others: list[str] = []
    machine = os.uname().machine
    for source in sources(entries):
        if source.arch not in ("", machine) or source.name.endswith((".sig", ".asc", ".sign")):
            continue
        one = parse(source)
        if one is None:
            others.append(visible_name(source.url))
        elif one.url not in found or (one.archive and not found[one.url].archive):
            found[one.url] = one
    return list(found.values()), others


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
        if full is None and not COMMIT.fullmatch(ref):
            continue
        # Only this program names what is on the right, so a ref cannot replace another.
        target = f"refs/vetaur/{hashlib.sha256(ref.encode()).hexdigest()[:16]}"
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
    path = work / "archive"
    checksum = _download(source, path)
    known = {p: blob for p, (mode, blob) in repository.files(commit).items() if mode != "160000"}
    # Every archive here comes from a forge that uses the older of Git's two hashes.
    same = 0
    added: dict[str, str] = {}
    changed: dict[str, str] = {}
    left_out = 0
    seen: set[str] = set()
    try:
        members = [(name, blob) for name, blob in _hashed(path)]
        first = {name.partition("/")[0] for name, _ in members}
        strip = len(first) == 1 and all("/" in name for name, _ in members)
        names = {(n.partition("/")[2] if strip else n): (n, blob) for n, blob in members}
        odd: dict[str, str] = {}
        for name, (inside, blob) in names.items():
            seen.add(name)
            if known.get(name) == blob:
                same += 1
            else:
                odd[inside] = name
        result = Archive(same, {}, {}, len(known.keys() - seen), 0, checksum)
        if not Archive(same, {}, dict.fromkeys(odd, ""), result.missing, 0, None).is_source:
            return result
        for inside, data in _contents(path, odd.keys()):
            name = odd[inside]
            if name in known and _is_filled_in(repository, known[name], data):
                same += 1
                continue
            if len(added) + len(changed) >= MAX_KEPT:
                left_out += 1
                continue
            blob = repository.git("hash-object", "-w", "--stdin", data=data).decode().strip()
            (changed if name in known else added)[name] = blob
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, ValueError, RuntimeError) as error:
        raise UpstreamError(f"cannot read {visible_name(source.name)}: {error}") from error
    finally:
        path.unlink(missing_ok=True)
    return Archive(same, added, changed, result.missing, left_out, checksum)


def _is_filled_in(repository: Repository, blob: str, data: bytes) -> bool:
    """Tell whether only `$Format:...$` differs, which Git fills in when it makes an archive."""
    first, *rest = re.split(rb"\$Format:[^$\n]*\$", repository.blobs([blob])[blob] or b"")
    if not rest or not data.startswith(first):
        return False
    at = len(first)
    for index, part in enumerate(rest):
        last = index == len(rest) - 1
        found = len(data) - len(part) if last and data.endswith(part) else data.find(part, at)
        # Without quotes or anything else that could end a string and start code.
        if found < at or not re.fullmatch(rb"[A-Za-z0-9 ,.:/()>+-]*", data[at:found]):
            return False
        at = found + len(part)
    return at == len(data)


def _download(source: Source, path: Path) -> bool | None:
    """Save a file, and say whether it is the one that the package names."""
    kind = next((k for k in SUMS if k in source.sums), None)
    result = hashlib.new(SUMS[kind]) if kind else None
    left = MAX_ARCHIVE
    try:
        with urllib.request.urlopen(source.url, timeout=READ_TIME) as reply, path.open("wb") as out:  # noqa: S310
            if not reply.url.startswith("https://"):
                raise UpstreamError("the download was sent on to an address without HTTPS")
            while data := reply.read(1024**2):
                left -= len(data)
                if left < 0:
                    raise UpstreamError(f"{visible_name(source.name)} is too large to review")
                out.write(data)
                if result:
                    result.update(data)
    except (OSError, http.client.HTTPException, ValueError) as error:
        name = visible_name(source.name)
        raise UpstreamError(f"cannot download {name}: {visible_name(str(error))}") from error
    return result.hexdigest() == source.sums[kind].lower() if result and kind else None


def _members(path: Path) -> Iterator[tuple[str, int, IO[bytes] | bytes]]:
    """Read each file of an archive in turn. Nothing is unpacked to disk."""
    left, count = MAX_UNPACKED, 0

    def take(size: int) -> None:
        nonlocal left, count
        left, count = left - size, count + 1
        if left < 0 or count > MAX_MEMBERS:
            raise ValueError("it is too large when unpacked")

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                take(info.file_size)
                if not info.is_dir():
                    with archive.open(info) as file:
                        yield _name(info.filename), info.file_size, file
        return
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            take(member.size)
            if member.issym():
                yield _name(member.name), len(member.linkname), os.fsencode(member.linkname)
            elif member.isreg() and (file := archive.extractfile(member)):
                yield _name(member.name), member.size, file
            elif member.islnk() and (file := archive.extractfile(member)):
                data = file.read(MAX_FILE + 1)
                yield _name(member.name), len(data), data


def _hashed(path: Path) -> Iterator[tuple[str, str]]:
    """Return the name that Git would give each file's content."""
    for name, size, file in _members(path):
        result = hashlib.sha1(b"blob %d\0" % size, usedforsecurity=False)
        if isinstance(file, bytes):
            result.update(file)
        else:
            while data := file.read(1024**2):
                result.update(data)
        yield name, result.hexdigest()


def _contents(path: Path, wanted: Iterable[str]) -> Iterator[tuple[str, bytes]]:
    wanted = set(wanted)
    for name, _, file in _members(path):
        if name in wanted:
            # One byte more shows that it is too large, and it is then only described.
            yield name, file if isinstance(file, bytes) else file.read(MAX_FILE + 1)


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
