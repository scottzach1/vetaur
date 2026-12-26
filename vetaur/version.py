"""Says which vetaur this is, and whether its origin has a newer one."""

import contextlib
import functools
import os
import re
import signal
import subprocess
from pathlib import Path

from vetaur.package import GIT, GIT_ENV

HERE = Path(__file__).resolve().parent.parent
TIMEOUT = 5
# What a private or proxied origin needs. This is vetaur's own clone, not a package.
KEEP_ENV = (
    *("HOME", "SSH_AUTH_SOCK", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"),
    *("http_proxy", "https_proxy", "no_proxy"),
)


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
    env = {**GIT_ENV, "GIT_SSH_COMMAND": f"ssh -o BatchMode=yes -o ConnectTimeout={TIMEOUT}"}
    env |= {name: os.environ[name] for name in KEEP_ENV if name in os.environ}
    try:
        process = subprocess.Popen(
            [*GIT, "-C", str(HERE), *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None
    with process:
        try:
            output = process.communicate(timeout=TIMEOUT)[0]
        except subprocess.TimeoutExpired:
            return None
        finally:
            # Git leaves the ssh or HTTPS program that it started behind.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    return None if process.returncode else output.decode(errors="replace").strip()
