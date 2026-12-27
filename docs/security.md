# Security model and limits

This document describes what vetaur trusts, what it protects against, how it isolates
itself and Claude Code, what data leaves the machine, and its known limits. For
architecture and implementation details, see [design.md](design.md). To report a
vulnerability, see [SECURITY.md](../SECURITY.md).

## Trust model

| Input | Trust level |
|---|---|
| Files in the package directory | Hostile |
| `.SRCINFO` | Hostile; a claim that may not match the `PKGBUILD` |
| AUR RPC metadata | Treated as accurate for maintainer names, but not evidence of safety |
| Model output | Untrusted text; can raise concern, never lower an automatic check |
| Local config, state, and installed code | Trusted |

Non-AUR Git repositories have no stored baseline, no state, and no AUR metadata. Files
that Git does not track are not read, and vetaur states that every time.

## What is and is not protected

vetaur aims to catch hijacked or tampered AUR packaging files (`PKGBUILD`, `.install`,
`.hook`, helper scripts, hidden files, binary changes, maintainer swaps, and new
download origins) before `makepkg` runs anything from an AUR package.

vetaur does **not**:

- **Prove a package safe.** A pass means nothing suspicious was found in the build
  files.
- **Review upstream software.** Downloaded source archives, prebuilt binaries, and
  `-git` commit movement are outside scope of the normal review. `vetaur deep` reviews
  part of it, on request.
- **Protect against code already running as your user.** Any process running as your
  user can edit vetaur's state, config, or `paru.conf`, write to the system journal, or
  edit vetaur's code when it runs from a clone. The package's code belongs to root.

## Isolation

### Reading the package safely

- **Python isolation:** `bin/vetaur` uses `#!/usr/bin/python3 -I` so Python never
  imports modules (such as a hostile `json.py`) from the package working directory, and
  adds only vetaur's own install directory to `sys.path`.
- **Safe Git calls:** Git is invoked by full path (`/usr/bin/git`) with
  `core.fsmonitor=false`, `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`,
  `GIT_NO_LAZY_FETCH=1`, `GIT_NO_REPLACE_OBJECTS=1`, `GIT_OPTIONAL_LOCKS=0`,
  `GIT_TERMINAL_PROMPT=0`, `PATH=/usr/bin`, `LC_ALL=C`, and a 30-second timeout.
- **No symlink traversal or special files:** working-tree files are opened segment by
  segment with `O_NOFOLLOW` (and `O_NONBLOCK` on the file, verifying `S_ISREG`).
  Symlinks, submodules, unresolved merge conflicts, named pipes, and missing or
  unreadable tracked files are refused.
- **No partial reviews:** vetaur refuses packages with more than 1,000 tracked files,
  more than 256 KB of text (including file names, counted after escaping), or more than
  2 MB of binaries. Padding cannot push malicious lines out of view.
- **Change detection during review:** after Claude and the user finish, vetaur hashes
  the package files again and fails if anything changed during the review.

### Isolating Claude Code

`claude -p` loads hooks and settings from a `.claude` directory in its working
directory, so vetaur never runs Claude inside the package directory:

- **Fixed executable:** calls `/usr/bin/claude` directly and never searches `PATH`.
- **Empty working directory:** runs in a fresh private temporary directory under
  `/run/user/<uid>` (or `/tmp` if that does not exist).
- **Restricted flags:** passes `-p --restricted --safe-mode --tools ""
  --strict-mcp-config --no-session-persistence --output-format json --system-prompt
  <text> --json-schema <schema>`.
- **Scrubbed environment:** passes only `HOME`, `LANG`, `CLAUDE_CONFIG_DIR`,
  `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, proxy variables (`HTTP_PROXY`,
  `HTTPS_PROXY`, `NO_PROXY`, and their lowercase forms), and `PATH=/usr/bin`.
- **Hard stop:** 180-second timeout and 1 MiB output limit. The entire process group is
  killed with `SIGKILL` afterwards and on Ctrl-C, `SIGTERM`, or `SIGHUP`.
- **Prompt boundaries and strict parsing:** every untrusted section sits between markers
  containing a fresh random 128-bit nonce. Hidden characters and invalid UTF-8 bytes are
  escaped. Claude's reply must exit 0, report `is_error: false`, and pass strict JSON
  validation (exact keys, no duplicate keys, no non-standard constants).
- **Facts cannot be overruled:** the final decision is the highest severity across
  automatic checks and model findings, with a minimum of `ASK` when Claude reports
  `complete: false`.

### Reviewing the source

`vetaur deep` handles more hostile data than the normal review, and gives Claude tools.

- **The source is never checked out or run.** It is fetched into a bare Git repository
  below `~/.cache/vetaur`, and only read with Git commands that turn off external diff
  programs. The source's `.gitattributes` cannot hide a change. Archives are
  downloaded to a temporary file, and read without unpacking them to disk.
- **Only HTTPS.** Git gets `protocol.allow=never` with an exception for `https`, no
  credential helper and no password prompt. Archive downloads cannot be redirected to
  anything but HTTPS either. Addresses and version names with unusual
  characters are refused. One file from Git is limited to 2 GiB, an archive to 512 MiB,
  and to 2 GiB unpacked. vetaur itself may use 4 GiB of memory.
- **Claude has six tools, all vetaur's own:** read a change or a file, list files, search,
  and show the log or a commit. They read from that Git repository and nothing else, so
  Claude cannot read your files, run commands or reach the network. Text from the source
  that talks Claude into something can therefore only change the verdict.
- **Claude Code starts with `--restricted`, `--tools ""` and `--strict-mcp-config`**, as
  in the normal review, but without `--safe-mode`, which would turn vetaur's tools off
  too.
- **The result can only add concerns.** They are stored for the exact package files, and
  the hook asks about them until you accept them. A deep review without concerns changes
  nothing. One that Claude calls incomplete counts as a concern.
- **vetaur itself counts what was read.** It does not rely on what Claude says it read.
  Binary files, files over 1 MiB and other repositories never count as read.

### Terminal, state, and log safety

- **Output escaping:** control, invisible, and invalid bytes in package-derived and
  model-derived text are shown as `<U+XXXX>` or `<0xXX>` escapes, and text is kept on a
  single line where needed so it cannot fake prompts or log entries.
- **Bounded display:** findings are shown worst-last right above the question. Model
  findings are capped at 20 (10 evidence lines each, 1,000 characters per line) while
  all automatic checks are always shown, so model output cannot push a fact off screen.
- **Safe prompting:** prompts read directly from `/dev/tty` and flush unread input first
  (`TCIFLUSH`), so keystrokes typed earlier for paru cannot answer a question. Without a
  terminal, everything except a plain pass is refused.
- **State files:** stored in `${XDG_STATE_HOME:-~/.local/state}/vetaur/<pkgbase>.json`
  with directory mode `0700` and file mode `0600`, written via temporary file, `fsync`,
  and atomic rename. `pkgbase` is checked against AUR naming rules before building a
  path. Relative `XDG_CONFIG_HOME` or `XDG_STATE_HOME` values are ignored so they cannot
  point inside the package directory.
- **System log:** entries are written to syslog (`LOG_AUTHPRIV`) with package text
  escaped. Because any process running as the user can write to syslog, the log is a
  record rather than tamper-proof proof.

## What is sent where

Outside the package repository, vetaur reads only its own config, state and cache files,
pacman's local database (`/var/lib/pacman/local`), and — for a new package in hook mode
— the committed `.SRCINFO` of other clones in paru's cache. Of that, only
this reaches Claude: from state, the findings you accepted, the time of the approval,
the earlier maintainers when they changed, and the approved files as the old side of the
diffs; from pacman's database, only whether the package is installed.

Network requests:

- **Anthropic (via your Claude Code account):** for each new or changed package, vetaur
  sends the package name, AUR maintainer usernames, the previous approval timestamp (if
  any), file count, automatic check findings, findings accepted at the last approval,
  unified diffs since the last approval, and the escaped text of every tracked
  non-binary file (with executable flags). Binary files are sent only as path,
  executable flag, byte size, and SHA-256 hash. AUR votes, submission dates, and other
  clones in paru's cache are shown only to you, not sent to Claude. Claude Code
  may add details of its own to a request, which vetaur does not control.
- **Anthropic, with `vetaur deep`:** also the package files, the commits in between with
  their authors' names and email addresses, the changes, and whatever Claude reads with
  the tools.
- **The source's own host, with `vetaur deep`:** Git and archive downloads over HTTPS. The
  AUR package is cloned from `aur.archlinux.org`.
- **`aur.archlinux.org`:** for each new or changed AUR package, vetaur queries
  `https://aur.archlinux.org/rpc/v5/info` with at most 20 validated names in total
  (`pkgbase` included, plus `pkgname` values from `.SRCINFO`), using a 10-second
  timeout, a 1 MiB reply cap, and Python's default User-Agent.
- **vetaur's Git origin (GitHub by default), only when it runs from a clone:** on
  `version`, `prime`, and reviews of changed packages,
  `git ls-remote origin refs/heads/main` checks whether a newer commit exists (5-second
  timeout; nothing is fetched or pulled).
- **Unchanged approved packages:** in the hook or a single-package review, no network
  calls are made, and nothing is written except one line in the journal. (In a clone,
  `vetaur prime` still checks vetaur's Git origin once at the start for a newer
  version.)

## Known limits

- **The build may not match the review across a multi-package run.** paru runs all
  `PreBuildCommand` hooks first, then builds packages one by one. Anything an earlier
  package's build runs, including upstream code that vetaur never reviews, can modify a
  later package before it builds.
- **Upstream code is not reviewed by the hook.** Source tarballs, prebuilt binaries, and
  `-git` commit movement are not inspected.
- **A deep review is not complete.** Claude reads a limited part of a large update, and
  a careful backdoor can pass. It covers what changed since the version before, not what
  was already there. Dependencies that are downloaded during the build, submodules and
  ready-built programs are not covered. For a `-git` package, the build may use a newer
  commit than the one that was reviewed. An archive could also be made so that makepkg
  unpacks something else from it than vetaur reads.
- **GitHub serves fork commits under the original repository URL.** A source pinned to a
  commit on GitHub keeps the original owner even if the commit came from a fork.
- **The model can make mistakes or be persuaded.** Automatic checks narrow what can slip
  through, but do not eliminate model error.
- **Running `makepkg` directly bypasses the hook.** So do builds started outside paru.
- **`paru -B` and PKGBUILD repositories run code early.** paru runs
  `makepkg --printsrcinfo` before `PreBuildCommand`, executing top-level `PKGBUILD`
  code. vetaur prints a warning when run in hook mode on a non-AUR repository. An
  AUR clone built with `paru -B` gets no warning.
- **Reused downloads and `SKIP` checksums.** `makepkg` reuses downloaded files left in
  the package directory, and sources with `SKIP` checksums are not verified by
  `makepkg`. Planting a local file requires code already running as your user.
- **A stranger could publish a `vetaur` on the AUR.** The real one is not there. Unless
  `IgnorePkg = vetaur` is set in `/etc/pacman.conf`, paru offers such a package as an
  update, and vetaur does not flag it as new because the name is already installed.
- **Binaries can still be approved unseen.** Binary files are flagged with
  `binary-changed`, but a user can still approve them through the explicit question.
