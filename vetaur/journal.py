"""Records every decision in the system log. Read it with `journalctl -t vetaur`."""

import re
import syslog

from vetaur import version
from vetaur.model import Finding, Level, Review, Snapshot
from vetaur.package import srcinfo
from vetaur.text import visible_name

MAX_TEXT = 500
INFO, NOTICE, WARNING = syslog.LOG_INFO, syslog.LOG_NOTICE, syslog.LOG_WARNING


def record(priority: int, text: str) -> None:
    """Write one line. The log is only a record, so nothing waits for it or needs it."""
    syslog.openlog("vetaur", syslog.LOG_PID, syslog.LOG_AUTHPRIV)
    line = " ".join(text.split("\n"))
    syslog.syslog(priority, f"{line} [vetaur {version.installed()}]")


def package(snapshot: Snapshot) -> str:
    """Name a package, its version and exactly which files were seen."""
    info = dict(reversed(srcinfo(snapshot.entries)))
    epoch = f"{info['epoch']}:" if info.get("epoch") else ""
    number = _word(f"{epoch}{info.get('pkgver', '?')}-{info.get('pkgrel', '?')}")
    return f"{visible_name(snapshot.pkgbase)} {number} (files {snapshot.digest[:16]})"


def reasons(facts: tuple[Finding, ...], review: Review) -> str:
    """List what was found, in words that cannot fake another part of the line."""
    found = [
        f"{f.level.name}:{_word(f.code)}{'' if f.source == 'fact' else ' (Claude)'}"
        for f in sorted((*facts, *review.findings), key=lambda f: -f.level)
        if f.level > Level.NOTE
    ]
    listed = ", ".join(found[:20]) or "nothing"
    if not review.complete:
        listed += ", and the review was incomplete"
    summary = review.summary[:MAX_TEXT].replace("\n", " ")  # Already escaped.
    return f"found {listed}; Claude said: {summary!r}"


def _word(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._:+~-]", "?", text)[:60]
