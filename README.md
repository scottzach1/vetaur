<h1 align="center">
  <img src="docs/media/banner.webp" alt="vetaur. Pre-build hook for paru: AI agent reviews AUR build files">
</h1>

<p align="center">
  <a href="https://github.com/scottzach1/vetaur/actions/workflows/checks.yml"><img src="https://github.com/scottzach1/vetaur/actions/workflows/checks.yml/badge.svg?branch=main" alt="Checks"></a>
  <a href="https://github.com/scottzach1/vetaur/actions/workflows/tests.yml"><img src="https://github.com/scottzach1/vetaur/actions/workflows/tests.yml/badge.svg?branch=main" alt="Tests"></a>
  <a href="https://github.com/scottzach1/vetaur/releases"><img src="https://img.shields.io/github/v/release/scottzach1/vetaur" alt="Latest version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/scottzach1/vetaur" alt="Licence"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.14%2B-blue" alt="Python 3.14 or later"></a>
</p>

vetaur is a small command line tool for Arch Linux. It hooks into
[paru](https://github.com/Morganamilo/paru) and has
[Claude Code](https://claude.com/claude-code) review an AUR package's build files before
`makepkg` runs anything from the package, then allows, asks about, or blocks the build.
It is for people who use paru, already have a Claude Code account, and want an extra
check for hijacked or tampered AUR packaging.

<p align="center">
  <img src="docs/media/demo.webp" alt="Terminal recording of paru running vetaur on two made-up packages. An update to paperlamp looks fine and builds without a question. An update to lanternfish adds a line that downloads and runs a script, so vetaur blocks it; the user does not type its name, so it is refused and nothing is built.">
</p>

*The packages in the recording are made up and the answers are Claude's own. The timing
is adjusted: waiting is shortened, and "looks fine" stays on screen a little longer than
in reality, where `makepkg` starts right away. paru's own review screen is switched off
(`SkipReview`) to keep the recording short; vetaur does not replace that screen and
works with or without it.*

## What it does

- **Hooks into paru before `makepkg` runs** for AUR packages, working with or without
  paru's own review screen.
- **Focuses on what changed.** Approved versions are saved (the baseline) so updates are
  diffed against them, and unchanged packages pass immediately.
- **Runs automatic checks first** for NUL bytes, hidden characters, invalid UTF-8,
  coding-agent or editor configs (`.claude`, `CLAUDE.md`, `AGENTS.md`, `.mcp.json`,
  `.envrc`, `.vscode`), maintainer changes, new packages, new download origins, new
  install scripts or hooks, changed binaries, and slow-to-diff files. Claude can raise a
  concern, never overrule an automatic check.
- **Reads every tracked file in full** (no partial reviews; refuses symlinks,
  submodules, or oversized packages) and runs Claude in an empty directory with tools
  disabled.
- **Fails closed.** Any error or timeout blocks the build unless you override on a
  terminal. Every decision is logged to the system journal.

- **Can review the upstream source too**, when you ask for it with `vetaur deep`. See
  [Reviewing the source](#reviewing-the-source).

### What is sent where, and what it costs

- **Anthropic (through your own Claude Code account):** the text of every file tracked
  in the package's repository, the package name, the AUR usernames of its maintainers,
  the results of the automatic checks, the diff since your last approval (if any), and
  the findings you accepted before. Binaries are sent only as name, executable flag,
  size, and SHA-256 hash. vetaur also sends the time of your last approval and the
  number of files, and adds nothing else from your computer. Claude Code may add details
  of its own to a request, which vetaur does not control.
- **With `vetaur deep`, also:** the source's commits with the names and email addresses of
  their authors, the changed files, and whatever else of the source Claude reads.
- **`aur.archlinux.org`:** package names are looked up to check maintainers (and to show
  age and votes for a new package; those are not sent to Claude).
- **GitHub (vetaur's own Git origin):** only when vetaur runs from a clone,
  `git ls-remote` checks `main` for a newer version. Nothing is fetched or installed.
- **Where the source is kept**, such as GitHub: only `vetaur deep` fetches from there,
  with Git and over HTTPS.

In the hook or a single-package review, an unchanged approved package makes no network
calls and costs nothing (in a clone, `vetaur prime` still checks GitHub once at the
start for a newer version of vetaur).

A review runs once per changed package, and took 3 to 14 seconds in the test runs below.
Rerunning on the same files with the same settings reuses the stored review. Each call
counts towards your Claude plan or API bill: trial calls for packages of 2 to 64 KB
reported $0.03 to $0.24 with the default model (`opus` at `medium` effort).

## Status and known limits

vetaur is new. The first version was finished on 26 December 2026, and so far only its
author has used it, on one computer.

In one test run each with `opus` at `medium` effort:

- **12 planted attacks** added as updates to approved packages: 11 blocked, 1 turned
  into a question (moving a source to another GitHub account while keeping its
  checksum), none passed.
- **29 real AUR packages**, treated as installed but without an approved version (as
  `vetaur prime` sees them): 28 passed, 1 asked (about Spotify's binary signing key).
- **The latest updates of all 29 packages:** all 29 passed.

The planted attacks were all reconstructions of known kinds, so one run does not show
how well subtler or unfamiliar attacks are caught.

Main limits:

- **A pass is not proof of safety.** Only the AUR packaging files are reviewed, not the
  upstream software, archives, prebuilt binaries, or `-git` commits they download.
  `vetaur deep` reviews part of that, when you run it.
- **Claude can be wrong or tricked.** Automatic checks reduce this risk but do not
  remove it.
- **Earlier builds can affect later ones.** paru runs all hooks first and then builds
  packages one by one, so anything an earlier package's build runs, including upstream
  code that vetaur never reviews, could alter a later package before it builds.
- **Local builds and direct `makepkg` are not covered.** For `paru -B` and PKGBUILD
  repositories, paru runs `makepkg --printsrcinfo` before the hook, running top-level
  `PKGBUILD` code (vetaur warns about this only when the directory is not a clone from
  the AUR). Direct `makepkg` bypasses the hook.
- **GitHub fork commits keep the original URL.** GitHub serves commits from any fork
  under the original repository's address.

See [docs/security.md](docs/security.md) for the trust model and full list of limits.

## Requirements

- Arch Linux with `paru` (only tried on Arch Linux itself; derivatives should work, but
  are untested)
- Python 3.14 or later (no extra Python packages needed)
- Git (`/usr/bin/git`)
- [Claude Code](https://claude.com/claude-code), signed in, at `/usr/bin/claude`

vetaur calls `/usr/bin/claude` directly and never searches `PATH`. The AUR package
`claude-code` installs it there; Anthropic's own installer does not. Logins that depend
on other environment variables (Bedrock, Vertex, a custom base URL) are not passed on
and will fail.

## Installing

1. Download the package and install it. Pacman installs Python and Git with it if they
   are missing:

```sh
curl -fLO https://github.com/scottzach1/vetaur/releases/latest/download/vetaur-any.pkg.tar.zst
sudo pacman -U vetaur-any.pkg.tar.zst
```

2. Add `IgnorePkg = vetaur` under `[options]` in `/etc/pacman.conf`. vetaur is not on the
   AUR, and without this line paru would offer you any package that somebody else
   publishes there under that name as an update. The commands above still update vetaur.

3. Add the hook to `~/.config/paru/paru.conf`:

```ini
[bin]
PreBuildCommand = /usr/bin/vetaur --hook .
```

> [!WARNING]
> paru reads only one config file. If `~/.config/paru/paru.conf` does not exist yet,
> start it with `Include = /etc/paru.conf`, or the system-wide settings will stop
> applying. If the file already has a `[bin]` section, put `PreBuildCommand` inside it.
> paru runs only one `PreBuildCommand`.

4. Optionally, review and approve the installed packages already in paru's cache (one
   Claude call per package; asks about anything that is not a plain pass, skips
   uninstalled clones, and installs nothing):

```sh
vetaur prime ~/.cache/paru/clone/*
```

To build the package yourself instead of downloading it:

```sh
git clone https://github.com/scottzach1/vetaur.git
cd vetaur/packaging && makepkg -si
```

### Moving from a clone

If you installed vetaur as a clone with a link in `/usr/local/bin`, do this in order, so
that paru never calls a command that is gone. Approvals and settings are kept.

1. Install the package and set `IgnorePkg`, as in steps 1 and 2 above.
2. In `~/.config/paru/paru.conf`, change the line to
   `PreBuildCommand = /usr/bin/vetaur --hook .`
3. Remove the old link and clone. The link would otherwise come first in `PATH`:

```sh
sudo rm /usr/local/bin/vetaur
rm -rf ~/.local/share/vetaur
```

### Updating

vetaur is not on the AUR. Refuse any update to it that paru offers from there.

`pacman -Syu` does not update vetaur, and the packaged v0.1.0 cannot tell you about a
newer version. Look at the [releases](https://github.com/scottzach1/vetaur/releases),
compare with `pacman -Q vetaur`, and install the new package with the same two commands.

### Uninstalling

Remove the `PreBuildCommand` line from `~/.config/paru/paru.conf` **first**, or paru
will refuse every AUR build because the command is missing. Then:

```sh
sudo pacman -R vetaur  # and remove it from IgnorePkg in /etc/pacman.conf
rm -rf ~/.local/state/vetaur ~/.config/vetaur ~/.cache/vetaur
```

If `XDG_STATE_HOME`, `XDG_CONFIG_HOME` or `XDG_CACHE_HOME` is set, the `vetaur`
directories are there instead. Past log entries stay in the system journal.

## Using it

When paru builds an AUR package, there are four outcomes:

- **Pass (`looks fine`):** allowed without a question and saved as the new baseline.
- **Question (`needs your decision`, or `nothing suspicious found, but it is new
  here`):** asks `y/N` (`y` or `yes` approves and saves the baseline; `?` shows
  changes). For a new package, also lists dependent clones in paru's cache plus AUR
  maintainers, dates, and votes.
- **Block (`BLOCKED`):** refused unless you type the exact package name (`?` shows
  changes). Allowing it saves it as the new baseline.
- **Failed review (`was NOT reviewed`):** on a Claude error or timeout, offers
  `[r]etry`, `[b]uild once anyway`, `?` (changes), or stop; if the package could not be
  read, only building once or stopping is offered. Building once requires typing the
  package name, warns that a package can cause failures on purpose, and is never saved
  as a baseline.

Without a terminal (`/dev/tty`), anything other than a plain pass is refused. Ctrl-C
and Ctrl-D always mean no.

### Reviewing the source

```sh
vetaur deep trayscale
```

This is not in v0.1.0. It needs vetaur [from a clone](CONTRIBUTING.md), or a later
release.

The normal review only sees the packaging. `vetaur deep` looks at the software itself. It
fetches the package from the AUR as it is now, fetches the source that it builds, and
compares that with the version before. Claude gets the commits and the changes, build
files first, and can read more of the source with a few read-only tools of vetaur's own.
Nothing from the source is run, and Claude has no other tools, files or network.

- **It can only add concerns.** It never approves a package. If it finds something, vetaur
  asks about it when paru builds exactly that version.
- **It checks downloads against Git.** Files that are only in the release archive, as in
  the xz backdoor, are listed and read first. Some projects add generated files to every
  release, so vetaur asks about those each time.
- **It says what it did not read.** Large updates do not fit in one review.
- **It needs source in Git**, or an archive from GitHub, GitLab or Codeberg. It cannot
  review programs that are only published ready-built, such as Chrome or Spotify. For a
  package that installs a ready-built program from a project with public source, it
  reviews the source, but cannot tell whether the program was built from it.
- **It costs more.** paru 2.2.1 (61 changed files) took about 25 seconds, with a reported
  cost of $1.28 in one run and $1.52 in another. trayscale 0.22.0 (159 changed files, 53
  of them read in full) took 36 seconds and $2.65 in one run. A run stops at $5.

In one test each, it blocked three attacks added to paru's real changes: a build script
that ran a hidden command, an unrelated dependency, and a script that sent SSH keys away
and told reviewers to ignore it. All three were plain once read. A careful backdoor can
still be missed, so "nothing suspicious found" does not mean safe.

### Going on without a package

A refusal or failed review stops the whole paru run. vetaur prints the `--ignore` flag
with every package name from `.SRCINFO` (for example, `paru -Syu --ignore lanternfish`).
If another package depends on it, ignore that package too.

### Commands

```
vetaur [--hook] DIR      review one package (--hook is used by paru)
vetaur prime DIR...      review many AUR clones to create baselines ahead of updates
vetaur deep PACKAGE      review the source that an AUR package builds (or DIR/, a clone)
vetaur forget PKGBASE    remove the stored approval and reviews of a package
vetaur version           show the commit and check for a newer one (clone only)
```

Exit codes: `0` allowed, `1` refused, `2` not reviewed, `3` usage or config error.

From the package, `vetaur version` prints `unknown`; use `pacman -Q vetaur` instead.

### Log

```sh
journalctl -t vetaur             # everything
journalctl -t vetaur -p warning  # refused, not reviewed, unreviewed build, or failed
```

### Settings

Optional settings in `~/.config/vetaur/config.toml` (or
`$XDG_CONFIG_HOME/vetaur/config.toml`):

```toml
model = "opus"
effort = "medium"
```

- `model` (default `"opus"`): any Claude Code model name made of letters, digits, and
  `._:/@[]-`, starting with a letter or digit (for example `"opus"`, `"sonnet"`, or
  `"haiku"`).
- `effort` (default `"medium"`): `"low"`, `"medium"`, `"high"`, `"xhigh"`, or `"max"`.

Unknown keys are an error. There is no option to skip packages or pass on failure.
Setting `NO_COLOR` disables coloured output.

## Documentation

- [Security model and limits](docs/security.md)
- [Design](docs/design.md)
- [Reporting security issues](SECURITY.md)
- [Contributing](CONTRIBUTING.md)

## Licence

BSD-2-Clause. See [LICENSE](LICENSE).
