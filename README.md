# vetaur

Has Claude review an AUR package's build files before anything in the package
runs, then allows or blocks the build. It hooks into paru.

**Status:** early development. It works, and let none of 12 planted attacks pass in a first
[measurement](docs/DESIGN.md#9-testing), but those are of known kinds.

It needs Python 3.14, Git and [Claude Code](https://claude.com/claude-code), signed
in. It has no other dependencies.

## Use

Link `bin/vetaur` into a directory on your `PATH`, and add this to
`~/.config/paru/paru.conf`:

```ini
[bin]
PreBuildCommand = /usr/local/bin/vetaur --hook .
```

paru then has every new or changed AUR package reviewed before it builds. An
unchanged one costs nothing. To review and approve the
installed packages in its cache, which installs nothing:

```sh
vetaur prime ~/.cache/paru/clone/*
```

Only the packaging is reviewed, not the software it downloads. A pass means that
nothing suspicious was found in those files, not that the package is safe.

Every decision goes to the system log:

```sh
journalctl -t vetaur             # everything
journalctl -t vetaur -p warning  # refused, failed or built without a review
```

vetaur says when there is a newer version, but never updates itself. `vetaur version`
checks as well.

The model and effort can be set in `~/.config/vetaur/config.toml`:

```toml
model = "opus"
effort = "medium"
```

## More

- [Design](docs/DESIGN.md)
- [Contributing](CONTRIBUTING.md)

## Licence

BSD-2-Clause. See [LICENSE](LICENSE).
