# Security policy

## Reporting a vulnerability

Report security issues privately in one of two ways:

- [GitHub Security Advisories](https://github.com/scottzach1/vetaur/security/advisories/new)
- Email: `me@zaci.dev`

## What counts as a security issue

- Anything that lets a package run code during a review.
- Anything that lets a package appear approved without being approved.
- Anything that hides files, changes, or characters from Claude or from the user.
- Anything that fakes vetaur's terminal output, questions, or log entries.

## What is not a security issue

A malicious package that Claude misses is a wrong verdict, not a vulnerability in
vetaur. Please open a normal GitHub issue for it, unless there is a general way to trick
vetaur or bypass its checks behind it.

## Supported versions

Only the latest release and `main` are supported.

## More

See [docs/security.md](docs/security.md) for the trust model, how Claude is isolated,
what data is sent where, and known limits.
