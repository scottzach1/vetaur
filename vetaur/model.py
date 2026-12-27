"""Shared types, strict JSON reading, and the final decision."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Literal, NoReturn, cast


class NotReviewedError(Exception):
    """The package was not reviewed. Never treated as a pass."""


class SnapshotError(NotReviewedError):
    """The package files cannot be read, or cannot be reviewed in full."""


class StateError(NotReviewedError):
    """Stored state cannot be read or written."""


class ReviewError(NotReviewedError):
    """Claude did not finish a review."""


class Level(IntEnum):
    NOTE = 0
    ASK = 1
    BLOCK = 2


@dataclass(frozen=True)
class Entry:
    path: str
    executable: bool
    data: bytes


@dataclass(frozen=True)
class Snapshot:
    pkgbase: str
    is_aur: bool
    entries: tuple[Entry, ...]
    digest: str


@dataclass(frozen=True)
class Finding:
    """One concern. Its text has hidden characters escaped, so it is safe to show."""

    source: Literal["fact", "model"]
    level: Level
    code: str
    path: str | None
    evidence: str
    explanation: str


@dataclass(frozen=True)
class Review:
    """A review that finished. A failed one raises instead."""

    summary: str
    complete: bool
    findings: tuple[Finding, ...]


def decide(facts: Sequence[Finding], review: Review) -> Level:
    """Return the highest level found. The model can raise a fact, never lower it."""
    floor = Level.NOTE if review.complete else Level.ASK
    return max([floor, *(f.level for f in (*facts, *review.findings))])


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def load_json(text: str | bytes) -> object:
    """Parse JSON. Python would otherwise let the last of two equal keys win."""
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_constant=_constant)
    except RecursionError as error:
        raise ValueError("JSON is nested too deeply") from error


def as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return cast("dict[str, object]", value)


def as_object(value: object, *keys: str) -> dict[str, object]:
    """Check for a JSON object with exactly these keys."""
    result = as_dict(value)
    if result.keys() != set(keys):
        raise ValueError(f"expected exactly these keys: {', '.join(keys)}")
    return result


def as_list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return cast("list[object]", value)


def as_str(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a string")
    return value


def as_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("expected true or false")
    return value
