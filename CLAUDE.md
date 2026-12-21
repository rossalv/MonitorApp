# MonitorApp: notes for Claude Code

A desktop dashboard (Python 3.10+, standard library plus optional curl_cffi) that runs
store monitors and sends alerts to Discord. README.md is for users; docs/ARCHITECTURE.md
explains the code, the HTTP API and how to add a store type.

## Tests

`python3 -m pytest -q` (about a minute). Tests use local fake stores, a fake Discord and
a fake GitHub; none of them need the internet.

## Releasing a new version

Users update with the in-app **Update and restart** button, which installs the newest
GitHub release. Releases are published by `.github/workflows/release.yml`, not by hand:
cloud sessions can't create releases or push tags, and the workflow doesn't need either.

1. On the working branch, set `__version__` in `monitorapp/__init__.py`: the minor number
   for new features (1.2.0 -> 1.3.0), the patch number for fixes only (1.2.0 -> 1.2.1).
2. Write the notes in `docs/releases/<version>.md`, in the style of the earlier files there:
   plain words for users, "## New: ..." sections, then "## Improvements" and "## Updating".
3. Run the tests.
4. Ask the user before going further. Pushing to main is what publishes the release, to
   every user, so the user must say yes to it explicitly each time.
5. Once they agree, push the branch to main (fast-forward only), for example
   `git push origin HEAD:main`.
6. The workflow sees the new version, runs the tests, checks the release zip the way the
   updater will, builds and checks MonitorApp.exe, and publishes release `v<version>` on that commit. Follow it with
   `gh api 'repos/rossalv/MonitorApp/actions/runs?branch=main&per_page=3'` and tell the user
   whether it published (or why it didn't). If it fails, fix the cause on the branch and
   push to main again (with the user's OK): a version that already has a release is skipped.

The updater only installs a release whose tag is `vX.Y.Z` and whose code says the same
`__version__`, and it never installs drafts or prereleases.
