# Contributing

Contributions, bug reports, and reports of wrong verdicts are welcome.

## Reporting a bug

Open an issue on GitHub and include:

- the command you ran and the full output;
- the output of `pacman -Q vetaur`, or of `vetaur version` in a clone;
- the relevant lines from `journalctl -t vetaur`;
- your `~/.config/vetaur/config.toml`, if you changed the defaults.

Anything you paste into an issue — including package files or logs — becomes public.
Remove private paths or secrets before posting.

For security vulnerabilities, do not open a public issue. Follow
[SECURITY.md](SECURITY.md) instead.

## Reporting a wrong verdict

If vetaur flags a safe package (false alarm) or misses a malicious one, open a GitHub
issue with:

- the AUR package name and commit (or the relevant build files);
- the version, as above, and the `model` and `effort` you used;
- the verdict and summary vetaur printed.

If a missed package relies on a general way to trick vetaur or bypass its checks, report
it privately via [SECURITY.md](SECURITY.md) instead.

## Development setup and testing

vetaur runs on Python 3.14 using only the standard library; there is no build step.
`bin/vetaur` runs straight from a clone. To use your clone in paru, link it with
`sudo ln -s "$PWD/bin/vetaur" /usr/local/bin/vetaur` and put
`/usr/local/bin/vetaur --hook .` in `PreBuildCommand`.

1. Clone the repository and enable the commit message hook:

```sh
git config core.hooksPath dev/hooks
```

2. Run the full check suite:

```sh
dev/check
```

`dev/check` runs two parts, which you can also run on their own:

- `dev/check lint` — uses [uv](https://docs.astral.sh/uv/) to install `ruff` and `ty`
  from `uv.lock` (wheels only, nothing published in the last week), runs
  `ruff format --check .`, `ruff check .`, `ty check`, and checks every commit message
  since `origin/main` against [dev/hooks/commit-msg](dev/hooks/commit-msg).
- `dev/check tests` — runs the `unittest` suite with `/usr/bin/python3 -W error`. It
  needs only Python 3.14, not `uv`, and includes a test that fails if `vetaur` imports
  anything outside the standard library.

GitHub Actions runs both parts in an Arch Linux container on pull requests, on `main`,
and weekly.

### Live tests

To also run the live tests against the real `/usr/bin/claude`:

```sh
VETAUR_LIVE=1 dev/check tests
```

This uses your own Claude Code account and counts towards your plan or API bill. It is
most useful when changing the prompt or checking a new version of Claude Code.

## Commit messages

Every commit is checked by [dev/hooks/commit-msg](dev/hooks/commit-msg) locally and in
CI.

The subject line follows [Conventional Commits](https://www.conventionalcommits.org):
`type(scope): summary`, in the imperative mood, with no trailing full stop, at most 72
characters, followed by a blank line.

The body has three parts:

1. **What changed and why**, including anything a reader would not expect.
2. **`Testing:`** how it was verified — the commands run, what they showed, and what was
   not tested. Only list checks that were actually run.
3. **The issue**, as `Refs #12`, or `Closes #12` when the commit finishes it. Separate
   several `Refs` with commas, as in `Refs #12, #13`, but put each `Closes` on its own
   line because GitHub closes only the first issue in a list. Every commit needs one, so
   open an issue first.

```
fix(snapshot): refuse symlinked tracked files

makepkg follows a symlinked PKGBUILD, but vetaur only read the link target,
so its content was never reviewed. Refuse the package instead.

Testing: unit tests cover a symlinked PKGBUILD and .claude. Not tested
through paru.

Refs #2
```

| Type | Use for |
|---|---|
| `feat` | New behaviour |
| `fix` | Corrected behaviour |
| `perf` | Same behaviour, faster or cheaper |
| `refactor` | Same behaviour, different code |
| `test` | Tests only |
| `docs` | Documentation only |
| `build` | Packaging and installation |
| `ci` | GitHub Actions |
| `chore` | Anything else that does not change behaviour |
| `revert` | Undoing an earlier commit |

| Scope | Use for |
|---|---|
| `cli` | Commands, questions, output, settings, the log, and the version check |
| `snapshot` | Reading package files, digests, diffs, escaping |
| `facts` | Automatic checks, AUR metadata, new-package details |
| `reviewer` | Prompt, schema, Claude subprocess, decision |
| `state` | Approvals and stored reviews |
| `paru` | The paru hook |
| `dev` | Development scripts and hooks |
| `deps` | Dependency updates |

Omit the scope for project-wide changes. If a change needs two scopes, split it into two
commits. Mark a breaking change with `!`, as in `feat(cli)!:`, and explain it in a
`BREAKING CHANGE:` footer, which the hook also checks.

## Pull requests

1. Branch from `main` as `type/short-name`, for example `fix/diff-budget`.
2. Keep commits small and focused; each commit should pass `dev/check` and keep runtime
   dependencies empty.
3. Open a pull request that links its issue and uses the same `type(scope): summary`
   format for its title.

Contributors do not need to sign commits with GPG or run a model review on their diff.
Those steps are handled by the maintainer when landing changes.

## For the maintainer

These rules apply when the maintainer lands changes:

1. Sign every commit with GPG.
2. Review the full diff locally with Gemini Neon, or Claude Fable when Neon is not
   available, and address the findings.
3. Once approved, rebase onto `main` and push the branch again. Wait until both checks
   have passed on that commit, then fast-forward `main` to it and push. GitHub refuses
   the push without them, and marks the pull request as merged afterwards.
4. When signing and landing a contributor's commits, preserve their original author.

Do not use GitHub's merge button. Its rebase option recreates the commits without their
GPG signatures.

```sh
git switch main && git merge --ff-only feat/snapshot && git push
```

Feature branches may be force-pushed freely. `main` cannot be rewritten or deleted.

### Releasing

1. Land a commit that sets `pkgver` in [packaging/PKGBUILD](packaging/PKGBUILD) and
   `version` in `pyproject.toml`, and adds the release notes. Set `pkgrel` back to 1.
2. Tag that commit as `vX.Y.Z`, sign the tag, push it, and publish a release for it.
3. The [package workflow](.github/workflows/package.yml) then builds the Arch package
   from the tag, tries it in a clean container, and adds it to the release. To run it by
   hand: `gh workflow run package.yml -f tag=vX.Y.Z`. It never replaces a file that is
   already there.
4. Check that the workflow passed. Until it has, the README's download link does not
   work, because it follows the latest release.

When Arch moves to a new Python, such as 3.15, build the package again: raise `pkgrel`,
delete the file from the release, and run the workflow by hand.
