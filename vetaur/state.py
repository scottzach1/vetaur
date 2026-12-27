"""Remembers what the user approved, and reviews they have not decided on."""

import base64
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from vetaur.config import own_directory
from vetaur.model import (
    Entry,
    Finding,
    Level,
    Review,
    Snapshot,
    StateError,
    as_bool,
    as_list,
    as_object,
    as_str,
    load_json,
)
from vetaur.package import PKGBASE, digest

VERSION = 1
SOURCES: dict[str, Literal["fact", "model"]] = {"fact": "fact", "model": "model"}


@dataclass(frozen=True)
class Approval:
    snapshot: Snapshot
    time: str
    maintainers: tuple[str, ...] | None  # None if they were unknown.
    findings: tuple[Finding, ...]


@dataclass(frozen=True)
class StoredReview:
    digest: str
    policy: str
    review: Review


@dataclass(frozen=True)
class State:
    approved: Approval | None = None
    last_review: StoredReview | None = None

    def review_for(self, snapshot: Snapshot, policy: str) -> Review | None:
        """Return the stored review, so running again cannot change the verdict."""
        last = self.last_review
        if last and (last.digest, last.policy) == (snapshot.digest, policy):
            return last.review
        return None

    def with_review(self, snapshot: Snapshot, policy: str, review: Review) -> State:
        _require_aur(snapshot)
        return State(self.approved, StoredReview(snapshot.digest, policy, review))


def approve(
    snapshot: Snapshot,
    review: Review,
    facts: tuple[Finding, ...],
    maintainers: tuple[str, ...] | None,
) -> State:
    """Make a baseline. It needs a finished review, so a failed one cannot."""
    _require_aur(snapshot)
    time = datetime.now(UTC).isoformat(timespec="seconds")
    return State(Approval(snapshot, time, maintainers, (*facts, *review.findings)))


def load(pkgbase: str) -> State:
    """Read the state. Only a missing file means there is no baseline."""
    path = _path(pkgbase)
    try:
        text = path.read_bytes()
    except FileNotFoundError:
        return State()
    except OSError as error:
        raise StateError(f"cannot read {path}: {error.strerror}") from error
    try:
        return _parse(load_json(text), pkgbase)
    except ValueError as error:
        raise StateError(
            f"{path} is damaged: {error}. To start over, run: vetaur forget {pkgbase}"
        ) from error


def save(pkgbase: str, state: State) -> None:
    """Replace the state in one step, so a crash leaves the old or the new one."""
    path = _path(pkgbase)
    approved, last = state.approved, state.last_review
    if approved and approved.snapshot.pkgbase != pkgbase:
        raise StateError(f"refusing to store another package as {pkgbase}")
    content = {
        "version": VERSION,
        "approved": approved
        and {
            "digest": approved.snapshot.digest,
            "time": approved.time,
            "files": [
                {
                    "path": e.path,
                    "executable": e.executable,
                    "data": base64.b64encode(e.data).decode("ascii"),
                }
                for e in approved.snapshot.entries
            ],
            "maintainers": approved.maintainers,
            "findings": [dump_finding(f) for f in approved.findings],
        },
        "last_review": last
        and {
            "digest": last.digest,
            "policy": last.policy,
            "summary": last.review.summary,
            "complete": last.review.complete,
            "findings": [dump_finding(f) for f in last.review.findings],
        },
    }
    write(path, content)


def write(path: Path, content: object) -> None:
    """Replace a file in one step."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")  # Mode 0600.
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                json.dump(content, file, indent=1)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as error:
        raise StateError(f"cannot write {path}: {error.strerror}") from error


def forget(pkgbase: str) -> bool:
    """Delete the state. Return whether there was any."""
    path = _path(pkgbase)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise StateError(f"cannot delete {path}: {error.strerror}") from error
    return True


def _require_aur(snapshot: Snapshot) -> None:
    """Refuse other packages, whose names could match one from the AUR."""
    if not snapshot.is_aur:
        raise StateError("only AUR packages are remembered")


def _path(pkgbase: str) -> Path:
    if not PKGBASE.fullmatch(pkgbase):
        raise StateError("not a valid AUR package name")
    return own_directory("XDG_STATE_HOME", ".local/state") / f"{pkgbase}.json"


def dump_finding(finding: Finding) -> dict[str, object]:
    return {**asdict(finding), "level": finding.level.name}


def _parse(value: object, pkgbase: str) -> State:
    top = as_object(value, "version", "approved", "last_review")
    if top["version"] != VERSION:
        raise ValueError("unknown version")
    approved = None if top["approved"] is None else _parse_approval(top["approved"], pkgbase)
    last = None if top["last_review"] is None else _parse_review(top["last_review"])
    return State(approved, last)


def _parse_approval(value: object, pkgbase: str) -> Approval:
    item = as_object(value, "digest", "time", "files", "maintainers", "findings")
    entries: list[Entry] = []
    for raw in as_list(item["files"]):
        file = as_object(raw, "path", "executable", "data")
        data = base64.b64decode(as_str(file["data"]), validate=True)
        entries.append(Entry(as_str(file["path"]), as_bool(file["executable"]), data))
    snapshot = Snapshot(pkgbase, True, tuple(entries), as_str(item["digest"]))
    if digest(entries) != snapshot.digest:
        raise ValueError("the files do not match their digest")
    names = item["maintainers"]
    return Approval(
        snapshot,
        as_str(item["time"]),
        None if names is None else tuple(as_str(n) for n in as_list(names)),
        parse_findings(item["findings"]),
    )


def _parse_review(value: object) -> StoredReview:
    item = as_object(value, "digest", "policy", "summary", "complete", "findings")
    review = Review(
        as_str(item["summary"]), as_bool(item["complete"]), parse_findings(item["findings"])
    )
    return StoredReview(as_str(item["digest"]), as_str(item["policy"]), review)


def parse_findings(value: object) -> tuple[Finding, ...]:
    return tuple(_parse_finding(item) for item in as_list(value))


def _parse_finding(value: object) -> Finding:
    item = as_object(value, "source", "level", "code", "path", "evidence", "explanation")
    source, level = as_str(item["source"]), as_str(item["level"])
    if source not in SOURCES:
        raise ValueError("unknown finding source")
    if level not in Level.__members__:
        raise ValueError("unknown level")
    return Finding(
        source=SOURCES[source],
        level=Level[level],
        code=as_str(item["code"]),
        path=None if item["path"] is None else as_str(item["path"]),
        evidence=as_str(item["evidence"]),
        explanation=as_str(item["explanation"]),
    )
