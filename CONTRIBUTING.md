# Contributing

## Commits

Commits follow [Conventional Commits](https://www.conventionalcommits.org):
`type(scope): summary`. Use the imperative, no full stop, and at most 72
characters. Sign every commit with GPG.

Every commit has a body with three parts:

1. **What changed and why**, including anything a reader would not expect.
2. **`Testing:`** how it was verified: the commands run, what they showed, and
   what was not tested. Only list checks that were really done.
3. **The issue**, as `Refs #12`, or `Closes #12` when the commit finishes it.
   Separate several with commas, as in `Refs #12, #13`, but give each `Closes`
   its own line. GitHub closes only the first issue in a list.

```
fix(snapshot): refuse symlinked tracked files

makepkg follows a symlinked PKGBUILD, but we only read the link target, so
its content was never reviewed. Refuse the package instead.

Testing: unit tests cover a symlinked PKGBUILD and .claude. Not tested
through paru.

Refs #2
```

| Type | For |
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

| Scope | For |
|---|---|
| `cli` | Commands, questions, output, settings, the log and the version check |
| `snapshot` | Reading package files, digests, diffs, escaping |
| `facts` | Deterministic checks, AUR metadata, what is shown about new packages |
| `reviewer` | Prompt, schema, Claude subprocess, decision |
| `state` | Approvals and stored reviews |
| `paru` | The paru hook |
| `dev` | Development scripts and hooks |
| `deps` | Dependency updates |

Leave the scope out when a change is project-wide. If it needs two scopes, it is
probably two commits. Mark a breaking change with `!`, as in `feat(cli)!:`, and
explain it in a `BREAKING CHANGE:` footer, which the hook also requires.

A hook checks this. Enable it once per clone:

```sh
git config core.hooksPath dev/hooks
```

## Changes

1. Branch from `main` as `type/short-name`, for example `feat/snapshot`.
2. Commit in small steps that each pass `dev/check`. It needs
   [uv](https://docs.astral.sh/uv/), which fetches the linter and type checker.
3. Review the full diff locally with Gemini Neon, or Claude Fable when Neon is not
   available, and deal with the findings.
4. Open a pull request that links its issue. Its title follows the same format.
5. Once approved, rebase onto `main`, push the branch again, then fast-forward
   `main` and push it. GitHub marks the pull request as merged.

Do not use GitHub's merge button. Its rebase option recreates the commits
without their GPG signatures.

```sh
git switch main && git merge --ff-only feat/snapshot && git push
```

Feature branches may be force-pushed freely. Rewrite `main` only on purpose,
and with `--force-with-lease`.
