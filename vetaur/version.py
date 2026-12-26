"""Says which vetaur this is, and whether its origin has a newer one."""

import functools
import re
import subprocess
from pathlib import Path

from vetaur.package import GIT, GIT_ENV

HERE = Path(__file__).resolve().parent.parent
TIMEOUT = 5


@functools.cache
def installed() -> str:
    """Return the commit, marked if files were changed, or "unknown"."""
    if not (HERE / ".git").exists():
        return "unknown"  # Or Git would look in the directories above.
    return _git("describe", "--always", "--dirty", "--exclude=*") or "unknown"


def outdated() -> bool | None:
    """Ask the origin for its main branch. Return None if that is unknown.

    Nothing is fetched or updated: new code should only arrive when the user pulls.
    """
    if not (HERE / ".git").exists():
        return None
    latest = (_git("ls-remote", "origin", "refs/heads/main") or "").partition("\t")[0]
    if not re.fullmatch(r"[0-9a-f]{40,64}", latest):
        return None
    # A commit that is not here yet is not an ancestor either.
    return _git("merge-base", "--is-ancestor", latest, "HEAD") is None


def _git(*args: str) -> str | None:
    env = {**GIT_ENV, "GIT_SSH_COMMAND": "ssh -o BatchMode=yes"}
    try:
        return subprocess.run(
            [*GIT, "-C", str(HERE), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=TIMEOUT,
            text=True,
            check=True,
        ).stdout.strip()
    except OSError, subprocess.SubprocessError, UnicodeDecodeError:
        return None
