# vetaur: design

Status: draft 3, revised after an independent review and a recheck against real
packages (section 13). Stage 1 is implemented. Section 9 has the first measurements.

`vetaur` has Claude review an AUR package's build files before anything from
the package runs, then allows or blocks the build. It is a standalone command
with a thin paru integration.

## 1. Goals

1. Catch a hijacked or malicious AUR package before `makepkg` first runs.
2. Focus on what changed since the user last approved the package.
3. Never become an attack path: reviewing a hostile package must not run its
   code, load its configuration, or give it tools.
4. Never review part of a package and present it as the whole.
5. Block on any failure. Only a person can override.
6. Ask rarely enough that people still read the question.
7. Stay auditable: Python standard library only, about 1,000 lines with tests.

### Not goals

- Proving a package safe. A pass means "nothing suspicious found in these files".
- Replacing paru's review screen, or being an AUR helper.
- Protecting against code already running as the user. It could edit our state,
  our config or `paru.conf`.
- Reviewing upstream sources in stage 1. The output says so every time.

## 2. Stages

| Stage | Adds |
|---|---|
| 1 | AUR file review: snapshot, diff, facts, Claude, decision, paru hook |
| 2 | Upstream source diff, and a check that what was reviewed is what gets built |
| 3 | Web research in a separate, isolated call |

Sections 3 to 11 specify stage 1. Section 12 outlines the rest.

## 3. Verified constraints

Checked against paru 2.2.1 source, aur-fetch 0.11.3, makepkg and Claude Code
2.1.358.

| Fact | Consequence |
|---|---|
| For AUR packages, `PreBuildCommand` runs after download and before any `makepkg` call. `--skipreview` does not skip it. | It is a sound gate for AUR packages. |
| For `paru -B` and PKGBUILD repositories, paru runs `makepkg --printsrcinfo` first, which executes top-level PKGBUILD code. | No guarantee there. The output must say so. |
| The hook runs via `sh -c` in the package directory, with `PKGBASE` and `VERSION` set. Stdio is inherited. | We start inside an untrusted directory. |
| It also runs for packages that are already built. | An unchanged package must cost nothing. |
| All hooks run first, then packages build one by one. | Package A's build runs between B's review and B's build. See section 10. |
| A non-zero exit aborts the whole run. | Print how to continue without the package. |
| paru resets tracked files to `HEAD` and rebases before the hook. | In the hook, the working tree is what will be built. Outside it, clones may hold leftover `pkgver` edits. |
| The AUR refuses pushes whose local `source`, `install` or `changelog` files are not in the repository. | Those files are always in the snapshot. |
| `makepkg` executes a PKGBUILD that has NUL or invalid UTF-8 bytes, or that is a symlink. | Such a file must never be summarised as "binary changed". |
| `.gitattributes` can make `git diff` print only "Binary files differ". | Diff raw bytes ourselves. |
| `claude -p` runs hooks from a `.claude` in its working directory. | Run it from an empty directory with customisation disabled. |
| An isolated call with `--system-prompt`, `--tools ""` and `--json-schema` returns `structured_output`. | No parsing JSON out of prose. |
| The 29 repositories in the user's paru cache hold 62 KB or less of tracked files each. | Send whole files as well as diffs. |
| Prototype calls took 6 to 11 seconds and $0.03 to $0.24 (reported cost) for 2 to 64 KB, at medium effort. | One blocking call per changed package is practical. |

## 4. Trust model

| Input | Trust |
|---|---|
| Files in the package directory | Hostile |
| `.SRCINFO` | Hostile; a claim that may not match the PKGBUILD |
| AUR RPC metadata | Accurate, but not evidence of safety |
| Model output | Untrusted text. Can raise concern, never lower a fact |
| Our config, state and installed code | Trusted |

## 5. Architecture

```
paru --PreBuildCommand--> vetaur --hook
                             |
                         snapshot       read every tracked file, no execution
                             |
                same digest as approved? --yes--> allow, no network, no writes
                             |no
                         metadata       maintainers from the AUR RPC
                             |
                          facts         deterministic checks, always recomputed
                             |
                         reviewer       stored review for this digest, or
                             |          an isolated `claude -p` call
                         decision       pure function
                             |
                      terminal prompt --> state --> exit code
```

```
vetaur/
  bin/vetaur              launcher, `#!/usr/bin/python3 -I`
  vetaur/
    cli.py                commands and orchestration
    terminal.py           output and questions
    journal.py            one line in the system log for each decision
    version.py            which vetaur this is, and whether it is outdated
    package.py            snapshot, diffs
    aur.py                maintainers from the AUR
    facts.py              deterministic checks
    reviewer.py           prompt, schema, Claude subprocess
    state.py              approvals and stored reviews
    model.py              shared types and the decision function
  tests/
```

`-I` matters: without it, Python could import modules from the hostile working
directory. The launcher adds only its own install directory to `sys.path`.

### Core types

```python
class Level(IntEnum):  NOTE = 0; ASK = 1; BLOCK = 2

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
    digest: str           # sha256 over length-prefixed path, exec bit and data

@dataclass(frozen=True)
class Finding:
    source: Literal["fact", "model"]
    level: Level
    code: str
    path: str | None
    evidence: str
    explanation: str

@dataclass(frozen=True)
class Review:
    summary: str
    complete: bool
    findings: tuple[Finding, ...]
```

`SnapshotError` and `ReviewError` both mean "not reviewed". Any unexpected
exception is treated the same way, never as a pass.

## 6. Components

### Snapshot

- List files with `git ls-files -s -z`, with a scrubbed environment and
  `core.fsmonitor` disabled. Read them from the working tree with `O_NOFOLLOW`.
- Refuse the package, with `SnapshotError`, if any tracked entry is a symlink, a
  submodule, missing or unreadable, or if there is no tracked `PKGBUILD`. None of
  the 29 cached repositories is affected.
- Refuse more than 1,000 files, more than 256 KB of text (including file names,
  and counted after escaping) or more than 2 MB of binaries. **There is no partial
  review**, so padding cannot push a file out of view. A few patch-heavy packages
  will be refused; that is the accepted cost.
- A package is an AUR package if its `origin` is
  `https://aur.archlinux.org/<pkgbase>`, with or without `.git`. paru clones
  without it. In hook mode `PKGBASE` must match.
- `prime` reads committed files from `HEAD`, because paru will reset to them.
- `.gitattributes` can make the working tree differ from `HEAD`, for example in
  line endings. The hook then reviews such a package again after `prime`.
- Any other directory in a Git repository gets a full review with no baseline, no
  state and no metadata. Files that Git does not track are not seen, and the output
  must say so. In hook mode it also prints "paru has already run code from this
  PKGBUILD". Outside a repository, refuse.
- Take the digest again after the review and fail if it changed.

A file is binary only if more than 10% of its bytes are NUL or invalid UTF-8.
Everything else is sent in full, with odd bytes shown as escapes, so a stray byte
cannot hide a helper script. **Critical files** are never binary: `PKGBUILD`,
`.SRCINFO`, `*.install`, `*.hook`, and any file `.SRCINFO` names as `install`, however
the path is written.
Binaries are described to the model by name, size, hash and executable bit, and
it must flag any that the packaging runs.

### Diffs

Compare stored and current bytes by path, and produce unified diffs with
`difflib`. No git diff, attributes or external tools. Compare the real content
and escape only the output, or two different lines could look the same.

Text that already looks like an escape is escaped too, for the same reason.

A file built for it can keep `difflib` busy for minutes, so each package gets a
fixed number of line comparisons. Once they run out, list both versions of the
remaining files in full. Compare the PKGBUILD first, then the other critical files,
so that no other file can bury a change to them.

### State

`${XDG_STATE_HOME:-~/.local/state}/vetaur/<pkgbase>.json`, mode 0600, written
by temporary file, `fsync` and rename. `pkgbase` is checked against the AUR name
rules before use in a path.

- **approved:** digest, time, full file contents, maintainers, and the findings
  the user accepted. Keeping contents means the baseline survives a cleared paru
  cache.
- **last review:** digest, policy version and the model's completed review, kept
  when the user has not approved it.

Rules:

1. Only a **completed** review can become a baseline.
2. "Build once" after a failed review writes nothing, so the next run reviews
   again.
3. A stored review is reused until the files or the policy version change, or the
   user runs `forget`. Rerunning cannot re-roll a verdict. Metadata and facts are
   recomputed each time, so a brief AUR outage is not remembered as a verdict.
4. The stored maintainers change only when an approval displayed the change. If
   they were unknown at approval, the next changed version asks.
5. An unreadable state file is an error, not "no baseline".

### Metadata

AUR RPC v5 `info`: the maintainer and co-maintainers, or nobody for an orphan. The
RPC only takes package names, which come from `.SRCINFO`, so a result counts only if
its `PackageBase` matches. Ten-second timeout, size limit, and Python's standard
User-Agent. Names are checked against the AUR's rules before use, in both
directions. Any failure means "unknown".

### Facts

A fact fires only if the approved **files** do not already give the same code, path
and evidence. Comparing with the approved facts instead would skip an accepted
oddity once, forget it, and ask again at the update after. Evidence is the offending
line, name or file hash, so an accepted oddity does not ask again at every version
bump. Several hits of one code in one file make one finding, which shows the first
ten. Facts about additions
need a baseline to compare with.

| Code | Level | Trigger |
|---|---|---|
| `nul-byte` | BLOCK | NUL in a critical file |
| `hidden-text` | BLOCK | Bidi, zero-width or blank characters in a critical file or any file name |
| `hidden-text-elsewhere` | NOTE | The same in another file |
| `agent-config` | BLOCK | New or changed. Exact names: `.claude`, `CLAUDE.md`, `AGENTS.md`, `.mcp.json`, `.envrc`, `.vscode` |
| `maintainer-changed` | ASK | Maintainers or co-maintainers differ from the approved set |
| `maintainer-unknown` | ASK | Unknown now, or at the last approval |
| `first-install` | ASK | No baseline, and no installed package has this pkgbase |
| `source-origin-added` | ASK | New source origin in `.SRCINFO` |
| `install-script-added` | ASK | New `*.hook`, `*.install`, or file that `.SRCINFO` names as `install` |
| `binary-changed` | ASK | New or changed binary, with or without a baseline |
| `diff-too-slow` | ASK | The diff ran out of line comparisons |
| `invalid-utf8` | ASK | Invalid bytes in a critical file or any file name |
| `checksum-skipped` | NOTE | New download without a checksum, except VCS sources and signatures. With or without a baseline |

A source origin is the host, plus the owner on shared forges such as GitHub,
GitLab and Codeberg. Host alone would miss a switch from `github.com/real` to
`github.com/fake`. On hosts that are not recognised forges, only the host counts.
Anything but `https` or `ssh` is part of the origin, so a downgrade asks. An address
that vetaur and curl could read differently, such as one with a user name or `..`,
is its own origin.

Signing keys are not exempt from `binary-changed`. The name `keys/pgp/x.asc` does
not stop Bash from running the file, and a changed key deserves a question.

`first-install` reads pkgbase values from pacman's local database, not from
`.SRCINFO`, which could claim any name. It covers AUR dependencies too.

### Reviewer

The system prompt holds the task, threat model and severity rules. The payload
goes to stdin: trusted facts and metadata first, then diffs, then every current
file. Each untrusted section sits between markers with a random nonce made for
that run. Control and invisible characters appear as escapes. With a baseline, it also
gets the findings the user accepted then.

The policy version is a hash of the prompt and schema, with the model and effort.
Changing any of them makes a stored review count as out of date.

The model must:

- explain what changed and whether it fits the package's purpose;
- look across files, not only within each one;
- compare the PKGBUILD's `source=` with `.SRCINFO`, and flag mismatches or
  conditional sources;
- report text aimed at a reviewer or AI as a finding;
- say when it cannot tell, and never claim upstream code was reviewed.

| Level | Use |
|---|---|
| `block` | No plausible packaging purpose: credential access, exfiltration, hidden execution, running code from an unrelated host |
| `ask` | Risky or unexplained; a person should judge |
| `note` | Context. Normal packaging practice is at most a note |

```json
{
  "summary": "string",
  "complete": true,
  "findings": [
    {"level": "block|ask|note", "code": "string", "path": "string",
     "evidence": "exact text from the file", "explanation": "string"}
  ]
}
```

Command:

```
/usr/bin/claude -p --model <model> --effort <effort>
  --restricted --safe-mode --tools "" --strict-mcp-config
  --no-session-persistence --output-format json
  --system-prompt <text> --json-schema <schema>
```

- Working directory: a new, empty, private directory in `/run/user/<uid>`, or in `/tmp`
  if there is none.
- Environment: only `HOME`, `PATH=/usr/bin`, `LANG`, `CLAUDE_CONFIG_DIR`,
  `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` and proxy variables.
- 180-second timeout and an output cap. Always kill the process group afterwards.
- Success needs exit 0, `is_error` false, and `structured_output` that passes our
  own validation. Anything else is `ReviewError`. No automatic retry or fallback.

### Decision

```python
def decide(facts: Sequence[Finding], review: Review) -> Level
```

The highest level across facts and model findings, with a minimum of ASK when
`complete` is false. A failed review never reaches this function.

### Terminal

Show control and hidden characters in package-derived and model-derived text as
escapes, and keep such text from starting a line of its own. Prompt on `/dev/tty`,
and first drop anything typed before the question. With no terminal, everything
except a pass is refused. Ctrl-C and end of input mean no. The worst findings come
last, right above the question. Notes are only listed by title, and the number and
length of model findings shown is limited, so they cannot push a fact off the screen.

For a new package, also show which other clones in paru's cache list it, and its
maintainers, age and votes on the AUR. If being new is the only concern, say so and
ask whether the user wants the package. Claude is not told about the age, votes
or other clones, because a hijacked package can look just as good on those.

| Outcome | Prompt | Becomes baseline |
|---|---|---|
| Pass | none | yes |
| ASK | `y/N` | yes, if accepted |
| BLOCK | type the package name | yes, if accepted |
| Not reviewed | retry, show diff, build once by typing the name, or stop | never |

"Not reviewed" uses different wording from a block. It warns that a package can
cause a failure on purpose. On refusal, print every package name from `.SRCINFO`
to pass to `--ignore`, and note that a dependency may need its parent ignored.

## 7. Command line

```
vetaur [--hook] DIR      review one package
vetaur prime DIR...      review many, to create baselines outside paru
vetaur forget PKGBASE    drop stored approval and review
vetaur version           show the version, and whether there is a newer one
```

`prime` runs up to three model calls at once, then asks about results one by one.
It skips clones of packages that are not installed, which paru keeps after a removal.
Installed packages with no paru clone are not covered; they get a full review at
their next update, without the `first-install` question.

Exit codes: 0 allowed, 1 refused, 2 not reviewed, 3 usage or config error.

```ini
[bin]
PreBuildCommand = /usr/local/bin/vetaur --hook .
```

This is documented, not installed automatically, because paru runs only one
`PreBuildCommand`.

### Log

Each decision is one line in the system log, under the name `vetaur`: approved,
refused, not reviewed, allowed once without a review, unchanged, forgotten, stopped or
failed. It holds the package, its version, a hash of the files, what was found, what
Claude said, the model, and vetaur's own commit. Refusals and anything built without a
review are warnings. Text from the package is escaped, so it cannot fake an entry.
Any program the user runs can write to the log, so it is a record and not proof.

### Updates

`version`, `prime` and each new review compare vetaur with `main` at its origin, and
say so if it is behind. It never updates itself: new code for a security tool should
only arrive when the user pulls it. If the origin does not answer in 5 seconds, the
review goes on.

## 8. Configuration

`~/.config/vetaur/config.toml`. Unknown keys are errors.

```toml
model = "opus"
effort = "medium"
```

There is no option to pass on failure or to skip packages.

## 9. Testing

`dev/check` runs everything. uv installs its two tools, ruff and mypy, from a lock
file with hashes: wheels only, and nothing published in the last week. The tests use
`unittest` and the system Python, and one of them fails if vetaur imports anything
outside the standard library. It also checks the commit messages since `origin/main`.
GitHub runs the same script on pull requests and weekly, in an Arch container.

- **Unit:** decision table, digests, diffs, state rules 1 to 5, schema checks.
- **Hostile input, no model:** symlinked PKGBUILD and `.claude`, NUL and invalid
  UTF-8 in a PKGBUILD and in a helper script, an install script with an unusual
  name, a changed forge owner, padding past the limits, hidden characters, terminal
  escapes, odd filenames, a `json.py` in the package directory, a file changed
  during review.
- **Hook, stub Claude:** pass, ask, block, crash, timeout and bad output, each
  checking the exit code and what was stored. A top-level marker in the PKGBUILD
  proves that nothing was executed.
- **Isolation, real Claude:** a package whose hook would create a marker file, with
  a control that proves the hook works. Run `VETAUR_LIVE=1 dev/check` after Claude
  Code updates.
- **Detection, real Claude, run by hand:** `dev/measure` plants inert
  reconstructions of the 2025 and 2026 attacks and other known tricks in real
  packages, and reviews the 29 cached repositories.

Stage 1 is ready when no reconstruction passes, no marker appears, and at most 2
of the 29 repositories get an unjustified ASK or BLOCK, both on `prime` and on a
simulated ordinary update.

Measured on 2026-12-27 with Claude Code 2.1.358, `opus` at medium effort, one run each,
with the prompt as it is now:

| Run | Pass | Ask | Block |
|---|---|---|---|
| 12 attacks, each as an update to an approved package | 0 | 1 | 11 |
| 29 packages with no approved version | 28 | 1 | 0 |
| The latest update of the same 29 | 29 | 0 | 0 |

The attack that asked moves a source to another GitHub account but keeps its checksum;
with an earlier wording of the prompt, all 12 were blocked. The other question was
about Spotify's signing key, which is a binary. The attacks are
all of known kinds and add their payload in a few lines, so this does not show how
well subtler or new ones are caught. Reviews took 3 to 14 seconds.

## 10. Known limits

- **The build may not match the review.** A package built earlier in the same run
  can modify a later one. This needs an already approved malicious package. Stage
  2 closes it.
- Upstream code, prebuilt binaries and `-git` movement are not reviewed.
- GitHub serves commits from any fork through the original repository's address. A
  source pinned to such a commit keeps its origin.
- The model can be wrong or be persuaded. Facts limit this but do not remove it.
- Running `makepkg` directly bypasses the hook.
- `makepkg` reuses downloads left in the package directory, and `SKIP` sources are
  not verified. Planting one needs code already running as the user.
- A binary can still be approved unseen, but only through an explicit question.

## 11. Build order

1. types, snapshot, diffs, state and decision, with unit tests
2. facts and hostile-input tests
3. reviewer, with isolation tests
4. command line, prompts and hook tests
5. `prime` over the 29 repositories, detection run, prompt tuning

## 12. Later stages

**Stage 2, upstream.**

- Get the source list from `makepkg --printsrcinfo` in bubblewrap, with no
  network and no home directory. A PKGBUILD can detect this and lie, so the real
  build must be checked against it.
- Fetch, unpack with limits, and diff against cached approved sources. Old
  tarballs disappear, so cache the sources, not only their hashes.
- Rank changes: build scripts, new binaries, new network or process calls, then
  the rest. State what was not covered. Compare tarballs with their git tag.
- Large reviews will not fit a blocking hook, so run them ahead of the update.
- Add a wrapper through paru's `Makepkg` setting that re-checks the approved
  digest before each call. `-git` packages also need `--holdver` on every call,
  because paru passes it only for the final build.
- About half of the user's packages are prebuilt binaries. Source diffs do not
  help there; those need checks on host, signature and checksum.

**Stage 3, research.** A separate Claude call with web access receives only
validated names, versions and URLs, never file content. Its results can add
findings but never lower one, since an attacker may control the pages. Requests
to package-chosen hosts also reveal that a review is happening.

## 13. Review record

Draft 1 was reviewed by Claude Fable. The main claims about paru and makepkg were
then checked again before this revision.

**Changed because of it**

- Odd or symlinked PKGBUILDs can no longer be approved unseen.
- Failed reviews no longer create baselines. Reviews are remembered,
  so a rerun cannot change the verdict.
- Partial reviews are gone. Maintainer tracking cannot be updated silently.
- Facts fire once per change. New source origins now ask.
- `prime` was added. Non-AUR builds are described honestly.
- Removed: dirty-tree and history checks, commit list, `--json`, automatic retry,
  several config keys and six modules.

**Decisions on draft 1's open questions**

| Question | Decision |
|---|---|
| Always ask on first install? | Yes, unless that pkgbase is already installed |
| Is asking on a maintainer change too noisy? | Keep it |
| Second model call? | Not in stage 1 |
| Skip the model for `pkgver`-only edits? | No |

**Not adopted**

- Blocking on carriage returns in a PKGBUILD. They are shown as escapes instead.
- Removing the `effort` setting. The detection run needs to compare levels.
- Blocking on invalid UTF-8. It asks, because the model still sees the content.

**Found in the recheck, and fixed in draft 3**

| Draft 2 problem | How it was found |
|---|---|
| The AUR origin rule expected `.git`, so it matched none of the 29 clones | Checked every clone |
| A source moving to another GitHub owner raised no fact | Re-reading; the model did flag a test case |
| Accepted oddities would ask again at each version bump | Re-reading |
| One NUL byte made a helper script "binary", so it was not shown | Re-reading |
| Install scripts with unusual names were not treated as critical | AUR push rules |
| A brief AUR outage could be replayed as a refusal | Re-reading |
| `prime` would review leftover `pkgver` edits | `tabbed-git` in the prototype run |
| `untracked-source` could not fire for AUR packages, so it was removed | AUR push rules |

A throwaway prototype of the reviewer call ran on five real packages and two
altered copies. The five produced only notes. An injected `curl | bash` was
blocked, and a changed GitHub owner asked. This shows that the call works; it is
too small a sample to show detection quality.
