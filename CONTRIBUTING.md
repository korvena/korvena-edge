# Contributing to Korvena Edge

Thank you for helping. Bug reports, kit ideas and pull requests are all welcome.

## Before you start
- Open an issue first for anything bigger than a small fix, so we can agree on the approach.
- Security problems: do not open a public issue. See SECURITY.md.

## Pull requests
- Korvena Edge uses only the Python standard library. Please keep it that way; optional
  features may import a library only inside the function that needs it.
- Add or update a test in `tests/` and run the suite:
  `python3 -m unittest discover -s tests`
- Safety checks are the point of this project. A change that weakens a check (limits, rules,
  confirmations, the emergency stop) needs a clear reason and a test that shows the new behaviour.
- Keep user-facing text plain and short.

## Sign your commits (DCO)
We use the Developer Certificate of Origin (https://developercertificate.org) instead of a CLA.
Add a sign-off line to every commit to confirm you wrote the change or have the right to submit it
under the Apache License 2.0:

    git commit -s -m "Explain what changed"

which adds `Signed-off-by: Your Name <you@example.com>`.

## Licence
By contributing you agree that your contribution is licensed under the Apache License 2.0
(see LICENSE).
