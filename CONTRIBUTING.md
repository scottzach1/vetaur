# Contributing

## Commits

Commits follow [Conventional Commits](https://www.conventionalcommits.org):
`type(scope): summary`. Use the imperative, no full stop, and at most 72
characters. Sign every commit with GPG.

Every commit has a body with:

1. **What changed and why**, including anything a reader would not expect.
2. **`Testing:`** how it was verified, and what was not tested. Only list checks
   that were really done.
3. **The issue**, if there is one, as `Refs #12` or `Closes #12`.

```
fix(snapshot): refuse symlinked tracked files

makepkg follows a symlinked PKGBUILD, but we only read the link target, so
its content was never reviewed. Refuse the package instead.

Testing: unit tests cover a symlinked PKGBUILD and .claude. Not tested
through paru.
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
| `cli` | Commands, prompts, terminal output, config |
| `snapshot` | Reading package files, digests, diffs |
| `facts` | Deterministic checks and AUR metadata |
| `reviewer` | Prompt, schema, Claude subprocess, decision |
| `state` | Approvals and stored reviews |
| `paru` | The paru hook |
| `dev` | Development scripts and hooks |
| `deps` | Dependency updates |

Leave the scope out when a change is project-wide. If it needs two scopes, it is
probably two commits. Mark a breaking change with `!`, as in `feat(cli)!:`, and
explain it in a `BREAKING CHANGE:` footer.

A hook checks the message format. Enable it once per clone:

```sh
git config core.hooksPath dev/hooks
```
