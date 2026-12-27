"""The commands: review one package, prime many, or forget one."""

import os
import signal
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from vetaur import (
    aur,
    deep,
    facts,
    journal,
    newcomer,
    reviewer,
    state,
    terminal,
    tools,
    upstream,
    version,
)
from vetaur.config import Config, ConfigError, load_config, own_directory
from vetaur.diffs import diff
from vetaur.journal import INFO, NOTICE, WARNING, record
from vetaur.model import Finding, Level, NotReviewedError, Review, Snapshot, SnapshotError, decide
from vetaur.package import PKGBASE, aur_pkgbase, read_snapshot, srcinfo
from vetaur.state import State
from vetaur.terminal import COLOURS, FAINT, GREEN, RED, YELLOW, ask, say
from vetaur.text import visible_name

USAGE = """\
usage: vetaur [--hook] DIR      review one package
       vetaur prime DIR...      review many, to approve them before an update
       vetaur deep PACKAGE      review the source that an AUR package or a DIR/ builds
       vetaur forget PKGBASE    drop what is stored about a package
       vetaur version           show the version, and whether there is a newer one"""

ALLOWED, REFUSED, NOT_REVIEWED, BAD_USAGE = range(4)
COMMANDS = ("prime", "deep", "forget", "version")
PARALLEL = 3
UNREAD = 5  # How many files to name that a deep review left out.


@dataclass(frozen=True)
class Case:
    """Everything known about a package before Claude is asked."""

    snapshot: Snapshot
    state: State
    maintainers: tuple[str, ...] | None
    changes: str
    facts: tuple[Finding, ...]
    deep: tuple[Finding, ...] = ()  # From a deep review that the user has not decided on.
    about: tuple[str, ...] = ()  # Helps to decide about a new package. Claude is not told.

    @property
    def name(self) -> str:
        return visible_name(self.snapshot.pkgbase)

    @property
    def label(self) -> str:
        return journal.package(self.snapshot)

    @property
    def approved(self) -> bool:
        approved = self.state.approved
        same = approved is not None and approved.snapshot.digest == self.snapshot.digest
        return same and not self.deep

    @property
    def known(self) -> tuple[Finding, ...]:
        """Return all that was found before Claude is asked about the packaging."""
        return (*self.facts, *self.deep)


def main(args: list[str]) -> int:
    """Run a command. Whatever goes wrong, the result is never "allowed"."""
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # ty: ignore[missing-union-attribute]
    # Otherwise Python would end at once, and leave Claude running.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.default_int_handler)
    where = visible_name(os.environ.get("PKGBASE", "") if "--hook" in args else " ".join(args))
    where = where[:200] or "a package without a name"
    try:
        match args:
            case ["prime", first, *rest]:
                return prime([Path(d) for d in (first, *rest)], load_config())
            case ["forget", name]:
                forgotten = any([state.forget(name), deep.forget(name)])
                if forgotten:
                    record(NOTICE, f"FORGOT what was stored about {visible_name(name)}")
                say("Forgotten." if forgotten else "Nothing was stored.")
                return ALLOWED
            case ["deep", target]:
                return review_source(target, load_config())
            case ["--tools", directory]:  # Started by Claude Code, for a deep review.
                tools.serve(Path(directory))
                return ALLOWED
            case ["version"]:
                say(f"vetaur {version.installed()}")
                if (old := say_if_outdated()) is not True:
                    say("Up to date." if old is False else "Cannot tell if there is a newer one.")
                return ALLOWED
            case ["--hook", directory]:
                return check(Path(directory), load_config(), hook=True)
            case [directory] if not directory.startswith("-") and directory not in COMMANDS:
                return check(Path(directory), load_config(), hook=False)
            case _:
                print(USAGE, file=sys.stderr)
                return BAD_USAGE
    except ConfigError as error:
        record(WARNING, f"FAILED on {where}: {visible_name(str(error))}")
        say(f"vetaur: {visible_name(str(error))}")
        return BAD_USAGE
    except NotReviewedError as error:
        what = "FAILED on" if args[0] == "forget" else "NOT REVIEWED"
        record(WARNING, f"{what} {where}: {error}")
        say(f"vetaur: {error}")
        return NOT_REVIEWED
    except KeyboardInterrupt:
        reviewer.stop()  # In case Claude had only just started.
        record(NOTICE, f"STOPPED by the user or a signal on {where}")
        say("\nvetaur: stopped, so nothing was approved")
        return REFUSED
    except Exception as error:
        text = f"unexpected {type(error).__name__}: {visible_name(str(error))}"
        record(WARNING, f"FAILED on {where}: {text}")
        say(f"vetaur: {text}")
        return NOT_REVIEWED


def check(directory: Path, config: Config, *, hook: bool) -> int:
    """Review the package in a directory, and ask if it is not a plain pass."""
    try:
        case = prepare(directory, hook=hook)
    except NotReviewedError as error:
        # There is nothing to retry or to show.
        name = os.environ.get("PKGBASE", "") if hook else directory.resolve().name
        name = visible_name(name)
        say(f"{name} was NOT reviewed: {error}", RED)
        return without_review(name, [name], error, allowed=build_once(name))
    if not case.snapshot.is_aur:
        say(f"{case.name} is not a clone from the AUR, so nothing about it is remembered.")
        say("Files that Git does not track are not reviewed.")
        if hook:
            say("paru has already run code from this PKGBUILD.", YELLOW)
    if case.approved:
        say(f"vetaur: {case.name} has not changed since you approved it")
        record(INFO, f"ALLOWED {case.label}: unchanged since it was approved")
        return ALLOWED
    say_if_outdated()
    while True:
        try:
            say(f"vetaur: asking Claude ({config.model}) about {case.name}...")
            review = ask_claude(case, config)
            break
        except NotReviewedError as error:
            say(f"{case.name} was NOT reviewed: {error}", RED)
            question = "[r]etry, [b]uild once anyway, or stop? (? shows the changes): "
            answer = choose(question, case).strip()
            if answer == "r":
                continue
            allowed = answer == "b" and build_once(case.name)
            if allowed:
                unchanged(directory, case)
            return without_review(case.label, package_names(case.snapshot), error, allowed=allowed)
    if not judge(case, review):
        say(f"{case.name} was refused.")
        how_to_skip(package_names(case.snapshot))
        record(WARNING, f"REFUSED {case.label}: {journal.reasons(case.known, review)}")
        return REFUSED
    # The files could have changed while Claude or the user was busy.
    unchanged(directory, case)
    approve(case, review, config)
    return ALLOWED


def without_review(label: str, names: list[str], error: Exception, *, allowed: bool) -> int:
    """End without a review. Nothing is stored, so the next run asks again."""
    if allowed:
        record(WARNING, f"ALLOWED ONCE WITHOUT REVIEW {label}: {error}")
        return ALLOWED
    how_to_skip(names)
    record(WARNING, f"NOT REVIEWED {label}: {error}")
    return NOT_REVIEWED


def approve(case: Case, review: Review, config: Config) -> None:
    """Make this the version that later ones are compared with, and log it."""
    if case.snapshot.is_aur:
        approval = state.approve(case.snapshot, review, case.known, case.maintainers)
        state.save(case.snapshot.pkgbase, approval)
        if case.deep:
            deep.accept(case.snapshot.pkgbase)
    asked = decide(case.known, review) > Level.NOTE
    how = "by the user" if asked else "without a question"
    found = journal.reasons(case.known, review)
    model = f"{config.model} {config.effort}"
    record(NOTICE if asked else INFO, f"APPROVED {case.label} {how}, with {model}: {found}")


def say_if_outdated() -> bool | None:
    if old := version.outdated():
        say(f"There is a newer vetaur. To get it, run: git -C {version.HERE} pull", YELLOW)
    return old


def prime(directories: list[Path], config: Config) -> int:
    """Review the committed files, which paru will reset to, and approve them."""
    say_if_outdated()
    cases, result = to_prime(directories)
    say(f"vetaur: {len(cases)} to review. This installs nothing.")
    with ThreadPoolExecutor(PARALLEL) as pool:
        try:
            jobs = [(case, pool.submit(ask_claude, case, config)) for case in cases]
            for case, job in jobs:
                try:
                    review = job.result()
                except NotReviewedError as error:
                    record(WARNING, f"NOT REVIEWED {case.label}: {error}")
                    say(f"{case.name} was NOT reviewed: {error}", RED)
                    result = NOT_REVIEWED
                    continue
                if judge(case, review):
                    approve(case, review, config)
                else:
                    record(WARNING, f"REFUSED {case.label}: {journal.reasons(case.known, review)}")
                    say(f"{case.name} was not approved")
                    result = max(result, REFUSED)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            reviewer.stop()
            raise
    return result


def to_prime(directories: list[Path]) -> tuple[list[Case], int]:
    """Return what needs a review, and NOT_REVIEWED if something could not be read."""
    cases: list[Case] = []
    absent: list[str] = []
    installed = facts.installed_pkgbases()
    result = ALLOWED
    for directory in directories:
        name = visible_name(str(directory))
        try:
            pkgbase = aur_pkgbase(directory)
            if pkgbase is None:
                raise SnapshotError("only clones from the AUR can be primed")
            if pkgbase not in installed:
                # paru keeps clones of what was removed, or was never installed.
                absent.append(pkgbase)
                continue
            case = prepare(directory, committed=True, installed=True)
        except NotReviewedError as error:
            record(WARNING, f"NOT REVIEWED {name}: {error}")
            say(f"{name} was NOT reviewed: {error}", RED)
            result = NOT_REVIEWED
            continue
        if case.name in (other.name for other in cases):
            say(f"{name} is skipped, because {case.name} was already given")
        elif not case.approved:
            cases.append(case)
    if absent:
        say(f"Skipped, because they are not installed: {', '.join(absent)}")
    return cases, result


def prepare(
    directory: Path, *, committed: bool = False, hook: bool = False, installed: bool | None = None
) -> Case:
    """Find out all that is known without Claude. `installed` saves looking it up again."""
    snapshot = read_snapshot(directory, committed=committed)
    if hook and snapshot.is_aur and os.environ.get("PKGBASE") != snapshot.pkgbase:
        raise SnapshotError("this is not the package that paru is about to build")
    if not snapshot.is_aur:
        found = facts.find_facts(snapshot, None, "", None, installed=False)
        return Case(snapshot, State(), None, "", found)
    stored = state.load(snapshot.pkgbase)
    last = deep.load(snapshot.pkgbase)
    concerns = last.concerns(snapshot.digest) if last else ()
    if last and not (concerns or committed) and last.concerns(last.digest):
        # Git can check files out with other line ends than those that it stores.
        concerns = last.concerns(read_snapshot(directory, committed=True).digest)
    case = Case(snapshot, stored, None, "", (), concerns)
    if case.approved:
        return case  # No network and no writes for an unchanged package.
    info = aur.lookup(snapshot.pkgbase, package_names(snapshot))
    people = info.maintainers if info else None
    changes = diff(stored.approved.snapshot, snapshot) if stored.approved else ""
    if installed is None:
        installed = snapshot.pkgbase in facts.installed_pkgbases()
    found = facts.find_facts(snapshot, stored.approved, changes, people, installed=installed)
    about: tuple[str, ...] = ()
    if not stored.approved and not installed:
        # Only in the hook is the directory sure to be in paru's cache.
        about = newcomer.describe(snapshot, info, directory.resolve().parent if hook else None)
    if last and concerns:
        about = (*about, f"Some of this is from your deep review on {last.time[:10]}.")
    return Case(snapshot, stored, people, changes, found, concerns, about)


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
    level = decide(case.known, review)
    reasons = {(f.source, f.code) for f in (*case.known, *review.findings) if f.level > Level.NOTE}
    only_new = review.complete and reasons == {("fact", "first-install")}
    verdict = {Level.NOTE: "looks fine", Level.ASK: "needs your decision", Level.BLOCK: "BLOCKED"}
    text = "nothing suspicious found, but it is new here" if only_new else verdict[level]
    say(f"{case.name}: {text}", GREEN if level is Level.NOTE else COLOURS[level])
    terminal.show(case.known, review)
    for line in case.about:
        say(f"  {line}")
    if level is Level.NOTE:
        return True
    if level is Level.ASK:
        question = "Do you want this package?" if only_new else "Allow it?"
        return choose(f"{question} [y/N, ? shows the changes]: ", case).strip() in ("y", "yes")
    question = f'To allow it anyway, type "{case.name}" (? shows the changes): '
    return choose(question, case) == case.name


def review_source(target: str, config: Config) -> int:
    """Review the source of a package. This can only add to what the hook asks about."""
    started = time.monotonic()
    cache = own_directory("XDG_CACHE_HOME", ".cache")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="deep-", dir=cache) as temporary:
        work = Path(temporary)
        directory = Path(target) if "/" in target or target == "." else deep.clone(target, work)
        snapshot = read_snapshot(directory, committed=True)
        name = visible_name(snapshot.pkgbase)
        last = deep.load(snapshot.pkgbase) if snapshot.is_aur else None
        say(f"vetaur: fetching the source of {name}...")
        with upstream.limited_memory():
            compared, others = deep.compare(directory, snapshot, last, work)
    if not compared:
        say(f"{name}: nothing in its sources can be reviewed. They are not kept in Git:", YELLOW)
        for other in others:
            say(f"  {other}")
        return NOT_REVIEWED
    with upstream.limited_memory():
        found = deep.find_facts(compared, last)
    for (one, *_), part, since, _, _ in compared:
        say(f"  {one.url} {one.ref}, compared with {since}: {len(part.changes)} changed files")
    say(f"vetaur: asking Claude ({config.model}) to look into it. This takes minutes...")
    result = deep.ask(snapshot, compared, others, found, config)
    if snapshot.is_aur:
        deep.save(snapshot, result, last)
    show_source(name, result)
    price = "" if result.cost is None else f", with a cost of ${result.cost:.2f} reported by Claude"
    say(f"  It took {deep.how_long(started)}{price}.", FAINT)
    reasons = journal.reasons(result.facts, result.review)
    level = result.level
    label = journal.package(snapshot)
    record(NOTICE if level is Level.NOTE else WARNING, f"DEEP REVIEW of {label}: {reasons}")
    if level is Level.NOTE:
        return ALLOWED
    if snapshot.is_aur:
        say("vetaur will ask about this when paru builds exactly this version of the package.")
    return REFUSED


def show_source(name: str, result: deep.Result) -> None:
    """Show what was found, and what was not looked at."""
    texts = {
        Level.NOTE: "nothing suspicious found in what was read of the source",
        Level.ASK: "something in the source needs your decision",
        Level.BLOCK: "the source looks DANGEROUS",
    }
    level = result.level
    say(f"{name}: {texts[level]}", GREEN if level is Level.NOTE else COLOURS[level])
    terminal.show(result.facts, result.review, source=True)
    read = result.total - len(result.unread)
    say(f"  Claude was shown all changes in {read} of {result.total} changed files.")
    if result.unread:
        shown = ", ".join(result.unread[:UNREAD])
        more = len(result.unread) - UNREAD
        say(f"  The first of the others: {shown}{f', and {more} more' if more > 0 else ''}")
    for other in result.others:
        say(f"  Not reviewed, because it is not kept in Git: {other}")
    say("  Not reviewed: anything it downloads while it is built.", FAINT)


def choose(question: str, case: Case) -> str:
    """Ask, and show the diff as often as the user wants. No package is called "?"."""
    while (answer := ask(question)).strip() == "?":
        empty = Snapshot(case.snapshot.pkgbase, True, (), "")
        say(case.changes or diff(empty, case.snapshot))
    return answer


def build_once(name: str) -> bool:
    """Ask whether to build without a review."""
    say("This is not a pass. A package can make its review fail on purpose.")
    question = f'To build it once without a review, type "{name}": '
    return bool(name) and ask(question) == name


def unchanged(directory: Path, case: Case) -> None:
    if read_snapshot(directory).digest != case.snapshot.digest:
        raise SnapshotError("the files changed during the review")


def how_to_skip(names: list[str]) -> None:
    if valid := [name for name in names if PKGBASE.fullmatch(name)]:
        say(f"To go on without it, add: --ignore {','.join(valid)}")
        say("If another package needs it, ignore that one too.")


def package_names(snapshot: Snapshot) -> list[str]:
    names = [value for key, value in srcinfo(snapshot.entries) if key == "pkgname"]
    return [name for name in dict.fromkeys(names) if PKGBASE.fullmatch(name)]
