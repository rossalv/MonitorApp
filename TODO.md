# MonitorApp: future features

Things to add later, not right now. Add new ideas to the list as they come up.

## Planned

### [ ] Remote control from my phone

Open MonitorApp on my phone to **add, delete, start and stop tasks** (and check
status and recent alerts) while the monitors keep running on my PC.

Notes for when we build it:

- Today the dashboard only listens on `127.0.0.1` and refuses other devices on
  purpose, because anyone who can reach it can change tasks and the webhook. Remote
  access therefore needs a login first.
- Proposed shape:
  - A Settings switch, "Allow access from my phone", that makes the app listen on the
    network and requires a password or a one-time pairing code (shown as a QR code on
    the PC, scanned with the phone).
  - A login session (cookie) on top of the existing request checks.
  - A phone-sized layout: today's UI is built for screens 1024px and wider.
- Away from home: use [Tailscale](https://tailscale.com) (a free private network
  between the PC and phone, no router setup) rather than opening a port on the router.
- Alternative or extra: control it from Discord with bot commands (`/tasks`,
  `/start`, `/stop`). This works anywhere with no network setup, since alerts already
  go to Discord, but it needs a Discord bot token.

### [ ] One-click Windows `.exe`

Download one `MonitorApp.exe` and double-click it: no Python install, no `run.bat`.
Settings and tasks stay in a `data` folder next to the `.exe` (the app already does
this when it is built as an exe). Needs a build script (e.g. PyInstaller) that bundles
the UI files and every monitor plugin, and a test on a clean Windows PC.

### [ ] "Send test alert" per task

A button on each task that posts a sample alert from that task to Discord, so I can
preview exactly what its messages look like (and check its webhook) without waiting
for a real restock.

### [ ] Update button (install the newest GitHub release)

The app checks GitHub for a newer release, shows "Update available" with what changed,
and one click downloads and installs it, then restarts. My tasks, settings, webhook and
everything else in `data/` are never touched.

Notes for when we build it:

- Needs proper releases: tag each version on GitHub (e.g. `v1.1.0`) with release notes,
  and bump `__version__` in `monitorapp/__init__.py` to match. The app compares that
  with GitHub's latest release (the repo is public, so no token is needed).
- Check on start and once a day; a Settings switch to turn the check off.
- Install: download the release zip, replace the app files, keep `data/` and `.venv`,
  then restart. `run.bat` already reinstalls packages when `requirements.txt` changes.
- Only download from github.com over HTTPS, and leave everything unchanged if the
  download or unzip fails partway.
- With the `.exe` (above), Windows won't let a running exe replace itself, so it needs a
  small helper that swaps the file after the app quits.
- If the folder is a `git clone`, a `git pull` does the same job.

## Ideas to consider

Suggestions that came up while building the app; delete any you don't want.

- [ ] Export / import tasks and proxy lists (back up or move to another PC).
