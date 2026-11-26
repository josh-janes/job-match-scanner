# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub: **Security → Report a
vulnerability** on this repository (a private security advisory). Don't open a public issue.
Include what you found, how to reproduce it, and the impact you expect. You'll get a reply
within a week.

## Supported versions

Only the latest release on the default branch gets security fixes.

## Scope

The security model, trust boundaries and the latest audit are in
[docs/security.md](docs/security.md). Prompt injection that changes a score is a known,
documented limitation. A way to make jobscan *act* on injected instructions (run commands,
read files outside the allowed folders, send data elsewhere) is in scope.
