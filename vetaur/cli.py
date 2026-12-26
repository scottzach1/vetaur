"""The commands: review one package, prime many, or forget one."""

import os
import re
import signal
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from vetaur import aur, facts, reviewer, state, terminal
from vetaur.model import Finding, Level, NotReviewedError, Review, Snapshot, SnapshotError, decide
from vetaur.package import PKGBASE, aur_pkgbase, diff, read_snapshot, srcinfo, visible_name
from vetaur.state import State
from vetaur.terminal import ask, say

USAGE = """\
usage: vetaur [--hook] DIR      review one package
       vetaur prime DIR...      review many, to approve them before an update
       vetaur forget PKGBASE    drop what is stored about a package"""

ALLOWED, REFUSED, NOT_REVIEWED, BAD_USAGE = range(4)
PARALLEL = 3
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]*")
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    model: str = "opus"
    effort: str = "medium"


@dataclass(frozen=True)
class Case:
    """Everything known about a package before Claude is asked."""

    snapshot: Snapshot
    state: State
    maintainers: tuple[str, ...] | None
    changes: str
    facts: tuple[Finding, ...]
    about: tuple[str, ...] = ()  # Helps to decide about a new package. Claude is not told.

    @property
    def name(self) -> str:
        return visible_name(self.snapshot.pkgbase)

    @property
    def approved(self) -> bool:
        approved = self.state.approved
        return approved is not None and approved.snapshot.digest == self.snapshot.digest


def main(args: list[str]) -> int:
    """Run a command. Whatever goes wrong, the result is never "allowed"."""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]
    # Otherwise Python would end at once, and leave Claude running.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.default_int_handler)
    try:
        match args:
            case ["prime", first, *rest]:
                return prime([Path(d) for d in (first, *rest)], load_config())
            case ["forget", name]:
                say("Forgotten." if state.forget(name) else "Nothing was stored.")
                return ALLOWED
            case ["--hook", directory]:
                return check(Path(directory), load_config(), hook=True)
            case [directory] if not directory.startswith("-") and directory not in COMMANDS:
                return check(Path(directory), load_config(), hook=False)
            case _:
                print(USAGE, file=sys.stderr)
                return BAD_USAGE
    except ConfigError as error:
        say(f"vetaur: {visible_name(str(error))}")
        return BAD_USAGE
    except NotReviewedError as error:
        say(f"vetaur: {error}")
        return NOT_REVIEWED
    except KeyboardInterrupt:
        reviewer.stop()  # In case Claude had only just started.
        say("\nvetaur: stopped, so nothing was approved")
        return REFUSED
    except Exception as error:
        say(f"vetaur: unexpected {type(error).__name__}: {visible_name(str(error))}")
        return NOT_REVIEWED


COMMANDS = ("prime", "forget")


def load_config() -> Config:
    base = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not base.is_absolute():  # Relative would mean inside the package.
        base = Path.home() / ".config"
    path = base / "vetaur/config.toml"
    try:
        values = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return Config()
    except (OSError, ValueError) as error:
        raise ConfigError(f"cannot use {path}: {error}") from error
    if unknown := values.keys() - {"model", "effort"}:
        raise ConfigError(f"unknown setting in {path}: {', '.join(sorted(unknown))}")
    config = Config(**values)
    if not isinstance(config.model, str) or not MODEL.fullmatch(config.model):
        raise ConfigError(f"model is not valid in {path}")
    if config.effort not in EFFORTS:
        raise ConfigError(f"effort in {path} must be one of: {', '.join(EFFORTS)}")
    return config


def check(directory: Path, config: Config, *, hook: bool) -> int:
    """Review the package in a directory, and ask if it is not a plain pass."""
    try:
        case = prepare(directory, hook=hook)
        if hook and case.snapshot.is_aur and os.environ.get("PKGBASE") != case.snapshot.pkgbase:
            raise SnapshotError("this is not the package that paru is about to build")
    except NotReviewedError as error:
        # There is nothing to retry or to show.
        name = os.environ.get("PKGBASE", "") if hook else directory.resolve().name
        name = visible_name(name)
        say(f"{name} was NOT reviewed: {error}", "1;31")
        if build_once(name):
            return ALLOWED
        how_to_skip([name])
        return NOT_REVIEWED
    if not case.snapshot.is_aur:
        say(f"{case.name} is not a clone from the AUR, so nothing about it is remembered.")
        say("Files that Git does not track are not reviewed.")
        if hook:
            say("paru has already run code from this PKGBUILD.", "33")
    if case.approved:
        say(f"vetaur: {case.name} has not changed since you approved it")
        return ALLOWED
    while True:
        try:
            say(f"vetaur: asking Claude ({config.model}) about {case.name}...")
            review = ask_claude(case, config)
            break
        except NotReviewedError as error:
            say(f"{case.name} was NOT reviewed: {error}", "1;31")
            question = "[r]etry, [b]uild once anyway, or stop? (? shows the changes): "
            answer = choose(question, case).strip()
            if answer == "b" and build_once(case.name):
                unchanged(directory, case)
                return ALLOWED
            if answer != "r":
                how_to_skip(package_names(case.snapshot))
                return NOT_REVIEWED
    if not judge(case, review):
        say(f"{case.name} was refused.")
        how_to_skip(package_names(case.snapshot))
        return REFUSED
    # The files could have changed while Claude or the user was busy.
    unchanged(directory, case)
    remember(case, review)
    return ALLOWED


def prime(directories: list[Path], config: Config) -> int:
    """Review the committed files, which paru will reset to, and approve them."""
    cases: list[Case] = []
    absent: list[str] = []
    installed = facts.installed_pkgbases()
    result = ALLOWED
    for directory in directories:
        try:
            pkgbase = aur_pkgbase(directory)
            if pkgbase is None:
                raise SnapshotError("only clones from the AUR can be primed")
            if pkgbase not in installed:
                # paru keeps clones of what was removed, or was never installed.
                absent.append(pkgbase)
                continue
            case = prepare(directory, committed=True)
        except NotReviewedError as error:
            say(f"{visible_name(str(directory))} was NOT reviewed: {error}", "1;31")
            result = NOT_REVIEWED
            continue
        if case.name in (other.name for other in cases):
            say(f"{visible_name(str(directory))} is skipped, because {case.name} was already given")
        elif not case.approved:
            cases.append(case)
    if absent:
        say(f"Skipped, because they are not installed: {', '.join(absent)}")
    say(f"vetaur: {len(cases)} to review. This installs nothing.")
    with ThreadPoolExecutor(PARALLEL) as pool:
        try:
            jobs = [(case, pool.submit(ask_claude, case, config)) for case in cases]
            for case, job in jobs:
                try:
                    review = job.result()
                except NotReviewedError as error:
                    say(f"{case.name} was NOT reviewed: {error}", "1;31")
                    result = NOT_REVIEWED
                    continue
                if judge(case, review):
                    remember(case, review)
                else:
                    say(f"{case.name} was not approved")
                    result = max(result, REFUSED)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            reviewer.stop()
            raise
    return result


def prepare(directory: Path, *, committed: bool = False, hook: bool = False) -> Case:
    snapshot = read_snapshot(directory, committed=committed)
    if not snapshot.is_aur:
        found = facts.find_facts(snapshot, None, "", None, installed=False)
        return Case(snapshot, State(), None, "", found)
    stored = state.load(snapshot.pkgbase)
    case = Case(snapshot, stored, None, "", ())
    if case.approved:
        return case  # No network and no writes for an unchanged package.
    info = aur.lookup(snapshot.pkgbase, package_names(snapshot))
    people = info.maintainers if info else None
    changes = diff(stored.approved.snapshot, snapshot) if stored.approved else ""
    installed = snapshot.pkgbase in facts.installed_pkgbases()
    found = facts.find_facts(snapshot, stored.approved, changes, people, installed=installed)
    about: list[str] = []
    if not stored.approved and not installed:
        if hook:
            needed = facts.needed_by(snapshot, directory.resolve().parent)
            if needed is not None:
                about.append(why_here(needed, snapshot.pkgbase))
        if info:
            about.append(standing(info))
    return Case(snapshot, stored, people, changes, found, tuple(about))


def why_here(needed: dict[str, str], pkgbase: str) -> str:
    if not needed:
        return "No other package in paru's cache lists it, so it is probably one you asked for."
    names = [clone if name == pkgbase else f"{clone} (as {name})" for clone, name in needed.items()]
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return f"In paru's cache, these list it as a dependency: {', '.join(names[:5])}{more}"


def standing(info: aur.Info) -> str:
    """Describe a package's standing on the AUR. A hijacked one can look just as good."""
    parts = [f"maintained by {', '.join(info.maintainers) or 'nobody'}"]
    if info.submitted is not None:
        parts.append(f"first submitted {datetime.fromtimestamp(info.submitted, UTC).date()}")
    if info.modified is not None:
        parts.append(f"last updated {datetime.fromtimestamp(info.modified, UTC).date()}")
    if info.votes is not None:
        parts.append(f"{info.votes} votes")
    return f"On the AUR: {', '.join(parts)}"


def ask_claude(case: Case, config: Config) -> Review:
    """Return the stored review if there is one, so that asking again changes nothing."""
    policy = reviewer.policy(config.model, config.effort)
    if stored := case.state.review_for(case.snapshot, policy):
        return stored
    prompt = reviewer.build_prompt(
        case.snapshot, case.state.approved, case.changes, case.facts, case.maintainers
    )
    review = reviewer.review(prompt, config.model, config.effort)
    if case.snapshot.is_aur:
        case_state = case.state.with_review(case.snapshot, policy, review)
        state.save(case.snapshot.pkgbase, case_state)
    return review


def judge(case: Case, review: Review) -> bool:
    """Show the result, and ask unless it is a plain pass."""
    level = decide(case.facts, review)
    reasons = {(f.source, f.code) for f in (*case.facts, *review.findings) if f.level > Level.NOTE}
    only_new = review.complete and reasons == {("fact", "first-install")}
    verdict = {Level.NOTE: "looks fine", Level.ASK: "needs your decision", Level.BLOCK: "BLOCKED"}
    text = "nothing suspicious found, but it is new here" if only_new else verdict[level]
    say(f"{case.name}: {text}", {Level.NOTE: "32"}.get(level, terminal.COLOURS[level]))
    terminal.show(case.facts, review)
    for line in case.about:
        say(f"  {line}")
    if level is Level.NOTE:
        return True
    if level is Level.ASK:
        question = "Do you want this package?" if only_new else "Allow it?"
        return choose(f"{question} [y/N, ? shows the changes]: ", case).strip() in ("y", "yes")
    question = f'To allow it anyway, type "{case.name}" (? shows the changes): '
    return choose(question, case) == case.name


def choose(question: str, case: Case) -> str:
    """Ask, and show the diff as often as the user wants. No package is called "?"."""
    while (answer := ask(question)).strip() == "?":
        empty = Snapshot(case.snapshot.pkgbase, True, (), "")
        say(case.changes or diff(empty, case.snapshot))
    return answer


def build_once(name: str) -> bool:
    """Let the user build without a review. Nothing is stored, so the next run asks again."""
    say("This is not a pass. A package can make its review fail on purpose.")
    question = f'To build it once without a review, type "{name}": '
    return bool(name) and ask(question) == name


def unchanged(directory: Path, case: Case) -> None:
    if read_snapshot(directory).digest != case.snapshot.digest:
        raise SnapshotError("the files changed during the review")


def remember(case: Case, review: Review) -> None:
    if case.snapshot.is_aur:
        approval = state.approve(case.snapshot, review, case.facts, case.maintainers)
        state.save(case.snapshot.pkgbase, approval)


def how_to_skip(names: list[str]) -> None:
    if valid := [name for name in names if PKGBASE.fullmatch(name)]:
        say(f"To go on without it, add: --ignore {','.join(valid)}")
        say("If another package needs it, ignore that one too.")


def package_names(snapshot: Snapshot) -> list[str]:
    names = [value for key, value in srcinfo(snapshot.entries) if key == "pkgname"]
    return [name for name in dict.fromkeys(names) if PKGBASE.fullmatch(name)]
