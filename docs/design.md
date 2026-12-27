# vetaur: design

vetaur has Claude review an AUR package's build files before anything from the package
runs, then allows or blocks the build. It is a standalone command with a thin paru
integration.

This document describes what exists today. For the trust model, isolation controls,
network privacy, and known limits, see [security.md](security.md).

## Goals

1. Catch a hijacked or malicious AUR package before `makepkg` first runs.
2. Focus on what changed since the package was last approved.
3. Never become an attack path: reviewing a hostile package must not run its code, load
   its configuration, or give it tools.
4. Never review part of a package and present it as the whole.
5. Block on any failure. Only a person can override.
6. Ask rarely enough that people still read the question.
7. Stay auditable: small, and only Python's standard library.

## Verified behaviour of paru, makepkg, and Claude Code

Checked against paru 2.2.1 source, aur-fetch 0.11.3, makepkg, and Claude Code 2.1.358.

| Fact | Consequence |
|---|---|
| For AUR packages, `PreBuildCommand` runs after download and before any `makepkg` call. `--skipreview` does not skip it. | It is a sound gate for AUR packages. |
| For `paru -B` and PKGBUILD repositories, paru runs `makepkg --printsrcinfo` first, which executes top-level `PKGBUILD` code. | No pre-execution guarantee there; the output warns the user. |
| The hook runs via `sh -c` in the package directory, with `PKGBASE` and `VERSION` set and stdio inherited. | vetaur starts inside an untrusted directory. |
| The hook also runs for packages that are already built. | An unchanged package must cost nothing. |
| All hooks run first, then packages build one by one. | An earlier package's build runs between a later package's review and build (see [Known limits](security.md#known-limits)). |
| A non-zero exit aborts the whole paru run. | Print how to continue without the package (`--ignore`). |
| paru resets tracked files to `HEAD` and rebases before the hook. | In hook mode, the working tree is what will be built. Outside it, clones may hold leftover `pkgver` edits. |
| The AUR refuses pushes whose local `source`, `install`, or `changelog` files are not in the repository. | Those files are always in the snapshot. |
| `makepkg` executes a `PKGBUILD` that has NUL or invalid UTF-8 bytes, or that is a symlink. | Such a file must never be summarised as "binary changed". |
| `.gitattributes` can make `git diff` print only "Binary files differ". | Diff raw bytes directly in Python. |
| `claude -p` runs hooks from a `.claude` directory in its working directory. | Run Claude from an empty private directory with customisation disabled. |
| An isolated call with `--system-prompt`, `--tools ""`, and `--json-schema` returns `structured_output`. | No parsing JSON out of prose. |
| A sample of 29 real AUR repositories held 62 KB or less of tracked files each. | Sending whole files as well as diffs is practical. |
| Trial calls took 6 to 11 seconds and $0.03 to $0.24 (reported cost) for 2 to 64 KB, at `medium` effort. | One blocking call per changed package is practical. |

## Architecture

```
paru --PreBuildCommand--> vetaur --hook
                             |
                         snapshot       read every tracked file, no execution
                             |
                same digest as approved? --yes--> allow, no network, no writes
                             |no
                         metadata       maintainers from the AUR RPC
                             |
                          facts         automatic checks, always recomputed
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
    config.py             user settings and XDG paths
    terminal.py           output and questions
    journal.py            one line in the system log for each decision
    version.py            installed version and update check
    package.py            snapshot: reads the files and parses .SRCINFO
    diffs.py              compares two snapshots
    text.py               escapes hidden characters and invalid bytes
    aur.py                maintainers, dates, and votes from the AUR RPC
    facts.py              automatic checks
    newcomer.py           extra context shown for new packages
    reviewer.py           prompt, schema, Claude subprocess
    deep.py               deep review: what to compare, prompt, and what it found
    upstream.py           fetches source with Git, compares archives with it
    tools.py              the read-only tools that Claude gets for a deep review
    state.py              approvals and stored reviews
    model.py              shared types, strict JSON, and the decision function
  tests/
```

`bin/vetaur` uses `-I` so Python cannot import modules from the untrusted package
directory, adding only vetaur's own install directory to `sys.path`.

Shared types and strict JSON helpers live in `model.py`. `SnapshotError`, `StateError`,
and `ReviewError` all subclass `NotReviewedError` and mean "not reviewed". Any
unexpected exception is handled the same way and never treated as a pass.

## Components

### Snapshot

- Lists tracked files with `git ls-files -s -z` (or `git ls-tree -r -z HEAD` when
  priming), using a scrubbed environment and `core.fsmonitor=false`. Working-tree files
  are opened with `O_NOFOLLOW` on every path segment and `O_NONBLOCK` on the file.
- Refuses the package with `SnapshotError` if any tracked entry is a symlink, submodule,
  unresolved merge conflict, non-regular file, missing, or unreadable, or if there is no
  tracked `PKGBUILD`.
- Refuses more than 1,000 files, more than 256 KB of text (including file names, counted
  after escaping), or more than 2 MB of binaries. There is no partial review; a few
  patch-heavy packages are refused as an accepted trade-off.
- Treats a repository as an AUR package only at the repository root when its local
  `remote.origin.url` is `https://aur.archlinux.org/<pkgbase>` (with or without `.git`;
  paru clones without it) and `<pkgbase>` matches `[a-z0-9][a-z0-9.+_-]*`. In hook mode,
  `PKGBASE` must match.
- `prime` reads committed files from `HEAD`, because paru resets tracked files to `HEAD`
  before building. If `.gitattributes` makes the working tree differ from `HEAD` (for
  example in line endings), the hook reviews the package again after `prime`.
- Any other Git repository gets a full review with no baseline, no stored state, and no
  AUR metadata. Untracked files are not read, and the output says so. In hook mode it
  also prints that paru has already run code from the `PKGBUILD`. Outside a Git
  repository, vetaur refuses.
- Re-computes the snapshot digest after the review and fails if any file changed.

A file is classified as binary only if more than 10% of its bytes are NUL or invalid
UTF-8, so a stray byte cannot hide a script. **Critical files** are never classified as
binary: `PKGBUILD`, `.SRCINFO`, `*.install`, `*.hook`, and any file `.SRCINFO` names as
`install` (normalised to match Git's path spelling). Binaries are described to Claude by
name, size, SHA-256 hash, and executable bit, and Claude is instructed to flag any that
the packaging runs.

### Diffs

Stored and current bytes are compared by path using Python's `difflib`, without
`git diff`, `.gitattributes`, or external tools. Comparisons run on the raw decoded text
and only the rendered diff output is escaped, so two different lines cannot collapse
into the same display string. Text that already looks like `<U+...>` or `<0x...>` is
escaped too for the same reason.

Because adversarial inputs can make `difflib` run for minutes, each package has a fixed
budget of 10,000,000 line comparisons across all files. Once the budget runs out, both
versions of the remaining files are listed in full and the `diff-too-slow` fact fires.
`PKGBUILD` is diffed first, then other critical files, then everything else, so large
auxiliary files cannot exhaust the budget before critical files are compared.

### State

Stored in `${XDG_STATE_HOME:-~/.local/state}/vetaur/<pkgbase>.json`, mode `0600` inside
a `0700` directory, updated by temporary file, `fsync`, atomic rename, and directory
`fsync`. `pkgbase` is validated against the AUR naming pattern before building a path.

- **`approved`:** digest, timestamp, full file contents (base64), executable flags,
  maintainers, and the findings accepted at approval. Storing full contents means the
  baseline survives a cleared paru cache.
- **`last_review`:** digest, policy version, and the completed model review, kept when
  the user has not approved the package yet.

Rules:

1. Only a completed review can become a baseline.
2. Allowing a single build after a failed review writes nothing, so the next run reviews
   again.
3. A stored review is reused until the files or policy version change, or the user runs
   `vetaur forget`. Rerunning cannot re-roll a verdict. Metadata and automatic checks
   are always recomputed, so a brief AUR outage is not remembered as a verdict.
4. Stored maintainers change only when an approval displayed the change. If maintainers
   were unknown at approval, the next changed version asks.
5. An unreadable or damaged state file is a `StateError`, never treated as "no
   baseline".

### Metadata

Queries AUR RPC v5 `info` for the maintainer and co-maintainers (or none for an orphan),
plus vote count, first-submitted date, and last-modified date (shown only for new
packages). Because the RPC accepts package names rather than `pkgbase`, vetaur queries
at most 20 validated names in total (`pkgbase` included, plus `pkgname` values from
`.SRCINFO`) and accepts a result only if its `PackageBase` matches. Requests use a
10-second timeout, a 1 MiB reply cap, and Python's default User-Agent. Package names are
validated before they are sent, and usernames when they come back. Any error produces
"unknown".

### Facts (automatic checks)

A fact fires only if the approved **files** do not already produce the same code, path,
and evidence. Comparing against previously stored facts instead would skip an accepted
oddity once, forget it, and ask again on the next update. Evidence is the offending
line, name, or file digest so an accepted oddity does not repeat at every version bump.
Multiple hits of one code in one file merge into a single finding showing the first 10
items. Checks for newly added origins or install scripts run only when a baseline
exists.

| Code | Level | Trigger |
|---|---|---|
| `nul-byte` | BLOCK | NUL byte in a critical file |
| `hidden-text` | BLOCK | Bidi, zero-width, or blank characters in a critical file, or invisible/control characters in any file name |
| `hidden-text-elsewhere` | NOTE | Invisible characters in a non-critical file |
| `agent-config` | BLOCK | New or changed file or directory named `.claude`, `CLAUDE.md`, `AGENTS.md`, `.mcp.json`, `.envrc`, or `.vscode` |
| `maintainer-changed` | ASK | Maintainers or co-maintainers differ from the approved set |
| `maintainer-unknown` | ASK | Maintainers unknown now, or unknown at the last approval |
| `first-install` | ASK | No baseline, and no installed package in pacman's database has this `pkgbase` |
| `source-origin-added` | ASK | New download origin in `.SRCINFO` compared with the baseline |
| `install-script-added` | ASK | New `*.hook`, `*.install`, or file named as `install` in `.SRCINFO` compared with the baseline |
| `binary-changed` | ASK | New or changed binary, with or without a baseline |
| `diff-too-slow` | ASK | The diff exhausted its line-comparison budget |
| `invalid-utf8` | ASK | Invalid UTF-8 bytes in a critical file or any file name |
| `checksum-skipped` | NOTE | New download without a checksum (except VCS sources and `.sig`/`.sign`/`.asc` signatures), with or without a baseline |

A download origin is the host, plus the owner on recognised shared forges (`github.com`,
`raw.githubusercontent.com`, `gist.github.com`, `gist.githubusercontent.com`,
`codeload.github.com`, `api.github.com`, `gitlab.com`, `codeberg.org`, `bitbucket.org`,
and `git.sr.ht`). Host alone would miss a switch from `github.com/real` to
`github.com/fake`. On other hosts, only the host counts. Any scheme other than `https`
or `ssh` is included in the origin, so a protocol downgrade asks. URLs that vetaur and
curl could parse differently (such as those containing a username, `.`, `..`, or `%` in
a forge path) are kept whole as their own origin.

Signing keys are not exempt from `binary-changed`: a path like `keys/pgp/key.asc` does
not stop Bash from executing a file, and a changed key deserves a question.

`first-install` reads `%BASE%` entries from `/var/lib/pacman/local/*/desc` rather than
trusting `.SRCINFO`. This covers AUR dependencies as well as explicitly requested
packages.

### Reviewer

The system prompt defines the task, threat model, and severity rules. Stdin receives the
trusted metadata and automatic checks first, followed by accepted prior findings and
diffs (when a baseline exists), then every current tracked file. Each untrusted section
sits between markers with a fresh random nonce, and hidden or non-UTF-8 characters are
escaped.

The policy version is a hash of the system prompt and JSON schema together with the
configured `model` and `effort`. Changing any of them invalidates stored reviews.

The model is instructed to:

- explain what changed and whether it fits the package's purpose;
- inspect across files, not only within each file;
- compare the `PKGBUILD`'s `source=` against `.SRCINFO` and flag mismatches or
  conditional sources;
- report text aimed at a reviewer or AI as a finding;
- say when it cannot tell and never claim upstream source code was reviewed.

| Level | Meaning |
|---|---|
| `block` | No plausible packaging purpose: credential access, exfiltration, hidden execution, or running code from an unrelated host |
| `ask` | Risky or unexplained; a person should judge |
| `note` | Context; normal packaging practice is at most a note |

Expected structured output schema:

```json
{
  "summary": "string",
  "complete": true,
  "findings": [
    {
      "level": "block|ask|note",
      "code": "string",
      "path": "string",
      "evidence": "exact text from the file",
      "explanation": "string"
    }
  ]
}
```

Claude Code is invoked as:

```
/usr/bin/claude -p --model <model> --effort <effort>
  --restricted --safe-mode --tools "" --strict-mcp-config
  --no-session-persistence --output-format json
  --system-prompt <text> --json-schema <schema>
```

Isolation details (working directory, scrubbed environment, timeout, reply cap, and
process-group cleanup) are documented in
[security.md](security.md#isolating-claude-code). Success requires exit code 0,
`is_error: false`, and a `structured_output` object that passes strict validation.
Anything else raises `ReviewError`, with no automatic retry or fallback.

### Deep review

`vetaur deep` runs apart from the hook, because it takes longer, costs more and depends on
other servers.

- **Sources:** `git+https` addresses, archives from GitHub, GitLab and Codeberg, release
  downloads from GitHub and Codeberg, and files from `raw.githubusercontent.com` are read
  from `.SRCINFO`. Everything else is listed as not reviewed.
- **What to compare with:** the last version of the source in the approved package, or
  else in the history of the AUR package. A source that follows a branch is compared
  with the last deep review, or with the commit named in the installed version. If there
  is neither, with 50 commits before, or with nothing if there are fewer. A tag that
  moved is compared with the commit it had in the last deep review.
- **Archives:** each file is hashed as Git would, and compared with the tag. Git changes
  some files when it makes an archive: line ends, if `.gitattributes` says so, and
  `$Format:...$`. There the text must be exactly what Git gives for that commit. Only
  shortened hashes, tag and branch names can depend on where the archive was made, and
  must look like such names. A release with none of the usual build files at its top, and
  under a tenth of the files in Git, is a ready-built program and is not compared.
- **Facts:** these ask: `archive-differs`, `archive-checksum`, `tag-moved`, `version-gone`
  (nothing to compare with any more), `build-unreadable` (a build file that is binary or
  too large) and `incomplete`. These are notes: new committers, other binary files, other
  repositories, a rewritten history, files that the archive leaves out, and ready-built
  programs.
- **Prompt:** the changes in order of risk, up to 200,000 characters: what runs during the
  build, code, tests, lock files, then documentation. The tools give 400,000 more.
- **Tools:** Claude Code starts `vetaur --tools DIR`, which speaks the Model Context
  Protocol on standard input and output. A sandbox around Claude's own file tools was
  the alternative. It would need another program, and would leave Claude's login within
  reach of those tools.
- **Limits:** 30 minutes and $5 for each run.
- **Result:** stored in `deep/<pkgbase>.json` beside the approvals, so that the format
  of those stays the same. Findings above `NOTE` count in the hook for the same package
  digest, even if the package was approved before.

### Decision

A pure function: the highest severity level across all automatic facts and model
findings, with a minimum of `ASK` when `complete` is `false`. Failed reviews never reach
this function.

### Terminal

Findings are printed worst-last right above the prompt, with notes listed by title only.
Output escaping, display limits, and `/dev/tty` handling are detailed in
[security.md](security.md#terminal-state-and-log-safety).

For a new package, vetaur also displays which other clones in paru's cache list it as a
dependency (in hook mode), plus its AUR maintainers, submission/update dates, and votes.
If `first-install` is the only concern above `NOTE`, vetaur says nothing suspicious was
found and asks whether the user wants the package. Claude is not given the votes, dates,
or dependent clones, because a hijacked package can look healthy on those signals.

| Outcome | Prompt | Becomes baseline |
|---|---|---|
| Pass | none | yes |
| `ASK` | `y/N` (`y` or `yes`) | yes, if accepted |
| `BLOCK` | type the package name | yes, if accepted |
| Not reviewed | retry, show changes, build once by typing the name, or stop | never |

"Not reviewed" uses distinct wording from a block and warns that a package can cause a
failure on purpose. On refusal or stop, vetaur prints every valid `pkgname` from
`.SRCINFO` as a `--ignore` argument and notes that a dependency may require ignoring its
parent too.

## Command line, log, updates, and configuration

```
vetaur [--hook] DIR      review one package
vetaur prime DIR...      review many AUR clones to create baselines outside paru
vetaur deep PACKAGE      review the source that a package builds (or DIR/, a clone)
vetaur forget PKGBASE    drop stored approval and reviews
vetaur version           show the installed version and whether there is a newer one (clone only)
```

`prime` runs up to 3 Claude calls in parallel, then presents any non-pass results one by
one. It skips clones whose `pkgbase` is not installed in pacman's database (paru leaves
removed clones behind). Installed packages without a paru clone are not covered; they
get a full review on their next update without triggering `first-install`.

Exit codes: `0` allowed, `1` refused, `2` not reviewed, `3` usage or config error.

paru integration is documented rather than installed automatically because paru supports
only one `PreBuildCommand`:

```ini
[bin]
PreBuildCommand = /usr/bin/vetaur --hook .
```

- **Log:** each decision writes one line to syslog under the identifier `vetaur`
  (`LOG_AUTHPRIV`), recording the outcome (approved, refused, not reviewed, allowed once
  without a review, unchanged, forgotten, stopped, or failed), package name, version,
  first 16 hex digits of the file digest, findings above `NOTE`, Claude's summary,
  model/effort (on approval), and installed vetaur commit (`unknown` when
  installed from the package). Refusals, failures, and builds without a review use
  `WARNING` priority.
- **Updates:** `version`, `prime`, and reviews of changed packages compare `HEAD` with
  `origin`'s `refs/heads/main` via `git ls-remote` (5-second timeout) and print a notice
  when behind. vetaur never updates itself automatically: new code for a security tool
  should arrive only when the user pulls it. The packaged v0.1.0 has no Git clone to
  compare, so it cannot tell.
- **Configuration:** `${XDG_CONFIG_HOME:-~/.config}/vetaur/config.toml` accepts only
  `model` (default `"opus"`) and `effort` (default `"medium"`, one of `low`, `medium`,
  `high`, `xhigh`, `max`). Unknown keys are an error. There is no option to skip
  packages or pass on failure.

## Testing

`dev/check` runs both lint and tests; see [CONTRIBUTING.md](../CONTRIBUTING.md) for
usage. `uv` installs `ruff` and `ty` from a hash-pinned lock file using wheels only
and excluding releases newer than one week. Unit tests run under `/usr/bin/python3` with
`-W error`, including a test that fails if `vetaur` imports anything outside the
standard library. `dev/check lint` also validates commit messages since `origin/main`.
GitHub Actions runs `dev/check lint` and `dev/check tests` as separate workflows in a
pinned Arch Linux container on pull requests, pushes to `main`, and weekly.

Test coverage includes:

- **Unit tests:** decision table, digests, diffs, diff budget, state rules 1 to 5,
  strict JSON and schema validation, config and version checks.
- **Hostile input (no model):** symlinked `PKGBUILD` and `.claude`, NUL and invalid
  UTF-8 in a `PKGBUILD` and helper script, unusual install-script names, changed forge
  owner, padding past size limits, hidden characters, terminal escapes, odd file names,
  a `json.py` inside the package directory, and a file modified during review.
- **Hook with stub Claude:** pass, ask, block, crash, timeout, and bad output, checking
  exit codes and stored state, with a top-level marker in the `PKGBUILD` proving nothing
  executed.
- **Isolation with real Claude (`VETAUR_LIVE=1`):** a package whose `.claude` hook would
  create a marker file, paired with a control run proving the hook fires when Claude is
  started inside the package directory.
- **Detection measurement (`dev/measure`, run by hand):** plants inert reconstructions
  of known 2025 and 2026 AUR attacks and other tricks into real packages, and reviews
  packages from a paru cache.

A prompt change is considered acceptable when no planted attack passes, no isolation
marker appears, and at most 2 of about 30 real packages receive an unjustified `ASK` or
`BLOCK` on both fresh review and simulated ordinary updates.

Measured on 2026-12-27 with Claude Code 2.1.358, `opus` at `medium` effort, one run
each:

| Run | Pass | Ask | Block |
|---|---|---|---|
| 12 planted attacks, each as an update to an approved package | 0 | 1 | 11 |
| 29 real packages with no approved version | 28 | 1 | 0 |
| The latest update of the same 29 packages | 29 | 0 | 0 |

The attack that asked moved a source URL to another GitHub account while keeping its
checksum. The question on the fresh run was about Spotify's binary signing key. Because
the attacks are all of known kinds and add their payload in a few lines, this does not
measure how well subtler or novel attacks are caught. Reviews took 3 to 14 seconds.

## Decisions

| Question | Decision |
|---|---|
| Ask about every new package? | Yes, unless that `pkgbase` is already installed |
| Is asking about a maintainer change too noisy? | Keep it; account takeover and adoption are how AUR packages get hijacked |
| Skip Claude when only `pkgver` changed? | No |
| Ask Claude twice? | No; one call per review |
| Block on carriage returns in a `PKGBUILD`? | No; show them as escapes |
| Block on invalid UTF-8? | No; ask, and still send the escaped content to Claude |
| Retry a failed review automatically? | No; the user decides |

## Possible future work

- **More of the source in a deep review:** the dependencies that a build downloads, and
  source lists from `makepkg --printsrcinfo` inside bubblewrap, for a `.SRCINFO` that
  does not match its `PKGBUILD`. A `PKGBUILD` can detect that and lie, so the real build
  must be checked against it. Prebuilt programs would rely on host, signature, and
  checksum checks.
- **Re-verifying the approved digest at build time:** wrap `makepkg` through paru's
  `Makepkg` setting to re-check the approved digest before each invocation, closing the
  multi-package race between hook and build. `-git` packages would also need `--holdver`
  on every call because paru passes it only on the final build.
- **Isolated web research:** a separate Claude call with web access that receives only
  validated package names, versions, and URLs — never file contents — and can only add
  findings, never lower one, since an attacker may control the pages. Fetching
  package-chosen hosts would also reveal that a review is happening, so it would need
  careful boundaries.
