"""Shows results and asks the user. A package never gets to draw on the screen."""

import os
import sys
import termios

from vetaur.model import Finding, Level, Review

COLOURS = {Level.NOTE: "2", Level.ASK: "33", Level.BLOCK: "1;31"}
MAX_TEXT = 1000


def say(text: str = "", colour: str = "") -> None:
    if colour and sys.stdout.isatty() and "NO_COLOR" not in os.environ:
        text = f"\x1b[{colour}m{text}\x1b[m"
    print(text, flush=True)


def show(facts: tuple[Finding, ...], review: Review, *, brief: bool) -> None:
    """Show the findings, worst first. Their text is already escaped."""
    say(f"  {_one_line(review.summary)}")
    for finding in sorted((*facts, *review.findings), key=lambda f: -f.level):
        where = f" in {finding.path}" if finding.path else ""
        title = f"  {finding.level.name:5} {_one_line(finding.code)}{_one_line(where)}"
        say(title, COLOURS[finding.level])
        if brief:
            continue
        say(f"        {_one_line(finding.explanation)}")
        for line in finding.evidence.split("\n") if finding.evidence else ():
            say(f"        > {_one_line(line)}")
    if not review.complete:
        say("  Claude could not review everything it was given.", COLOURS[Level.ASK])
    say("  Only the packaging was reviewed, not the software it downloads.", "2")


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
        return os.read(tty, 4096).decode(errors="replace").strip()
    except OSError, termios.error:
        return ""
    finally:
        os.close(tty)


def _one_line(text: str) -> str:
    """Keep text from faking a line of our own."""
    text = " ".join(text.split("\n"))
    return text if len(text) <= MAX_TEXT else f"{text[:MAX_TEXT]}..."
