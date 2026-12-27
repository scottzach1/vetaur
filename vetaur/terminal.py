"""Shows results and asks the user. A package never gets to draw on the screen."""

import os
import sys
import termios

from vetaur.model import Finding, Level, Review

GREEN, YELLOW, RED, FAINT = "32", "33", "1;31", "2"
COLOURS = {Level.NOTE: FAINT, Level.ASK: YELLOW, Level.BLOCK: RED}
MAX_TEXT = 1000
MAX_LINES = 10
MAX_FINDINGS = 20


def say(text: str, colour: str = "") -> None:
    if colour and sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        text = f"\x1b[{colour}m{text}\x1b[m"
    print(text, flush=True)


def show(facts: tuple[Finding, ...], review: Review, *, source: bool = False) -> None:
    """Show the findings, worst last, right above the question.

    What Claude says is limited, so that a package which tricked it cannot push the
    facts off the screen. Notes are only named, except about the source.
    """
    say(f"  {_one_line(review.summary)}")
    said = sorted(review.findings, key=lambda f: -f.level)
    if len(said) > MAX_FINDINGS:
        say(f"  {len(said) - MAX_FINDINGS} less serious findings are not shown.")
    shown = (*said[:MAX_FINDINGS], *facts)
    for finding in sorted(shown, key=lambda f: (f.level, f.source == "fact")):
        where = f" in {finding.path}" if finding.path else ""
        title = f"  {finding.level.name:5} {_one_line(finding.code)}{_one_line(where)}"
        say(title, COLOURS[finding.level])
        if finding.level is Level.NOTE and not source:
            continue
        say(f"        {_one_line(finding.explanation)}")
        lines = finding.evidence.split("\n") if finding.evidence else []
        # Facts are already limited, and end with how many are left out.
        limit = MAX_LINES if finding.source == "model" else len(lines)
        for line in lines[:limit]:
            say(f"        > {_one_line(line)}")
        if len(lines) > limit:
            say(f"        and {len(lines) - limit} more lines")
    if not review.complete:
        say("  Claude could not review everything it was given.", YELLOW)
    if not source:
        say("  Only the packaging was reviewed, not the software it downloads.", FAINT)


def ask(question: str) -> str:
    """Ask on the terminal itself. Without one, or without an answer, return ""."""
    try:
        tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        say("There is no terminal to ask on.")
        return ""
    try:
        # Drop what was typed before the question, which may be meant for paru.
        termios.tcflush(tty, termios.TCIFLUSH)
        os.write(tty, question.encode())
        # The terminal sends one line at a time, and nothing for Ctrl-D.
        return os.read(tty, 4096).decode(errors="replace").rstrip("\r\n")
    except OSError, termios.error:
        return ""
    finally:
        os.close(tty)


def _one_line(text: str) -> str:
    """Keep text from faking a line of our own."""
    text = " ".join(text.split("\n"))
    return text if len(text) <= MAX_TEXT else f"{text[:MAX_TEXT]}..."
