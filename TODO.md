# MonitorApp: future features

Things to add later, not right now. Add new ideas to the list as they come up.

## Planned

### [x] Remote control from my phone (done in v1.1.0: Settings → Phone access)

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

### [x] One-click Windows `.exe`

Download one `MonitorApp.exe` and double-click it: no Python install, no `run.bat`.
Settings and tasks stay in a `data` folder next to the `.exe`. Built with PyInstaller by
`packaging/build_exe.py`, checked on a Windows runner, attached to every release, and it
updates itself (details in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#monitorappexe)).
Still open: it isn't code-signed, so Windows SmartScreen warns the first time it runs.

### [ ] "Send test alert" per task

A button on each task that posts a sample alert from that task to Discord, so I can
preview exactly what its messages look like (and check its webhook) without waiting
for a real restock.

### [x] Update button (done in v1.1.0: Settings → Updates)

The app checks GitHub for a newer release, shows "Update available" with what changed,
and one click downloads and installs it, then restarts. My tasks, settings, webhook and
everything else in `data/` are never touched.

How it ended up (details in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#updates)):

- Each version is a GitHub release tagged `v1.2.0` with release notes, and
  `__version__` in `monitorapp/__init__.py` must match the tag (the app refuses a
  release where it doesn't).
- Checks on start and once a day; Settings → Updates has the switch and a "Check for
  updates" button.
- Downloads only from GitHub over HTTPS, checks the whole zip first, backs up every file
  it replaces, and puts everything back if anything fails or the new version doesn't
  start. `run.bat` / `run.sh` restart it and install a changed `requirements.txt`.
- A `git clone` is told to use `git pull`.
- The `.exe` updates too: it renames itself `MonitorApp.old.exe` and the new one takes
  its place.

### [ ] Run in the background, no console window

Done so far: `run.bat` starts MonitorApp with `pythonw.exe`, so there is no console window
once it runs (the console still shows for a moment while `run.bat` checks the setup), and
what the console showed goes to `data/logs/console.log`. Still to do:

- A tray icon next to the clock (like Discord) with Open dashboard, Start all / Stop all
  and Quit. Closing the dashboard window leaves the monitors running.
- Optional "Start with Windows" switch in Settings.
- Save and quit cleanly when Windows logs off or shuts down (without a console the app
  isn't told; it needs a hidden window for that).
- No console at all, not even for a moment: a shortcut or the `.exe`.
- Goes together with the one-click `.exe` (built as a windowed app). Tray icon library:
  `pystray` (small, pure Python).

### [ ] Window that matches the app's theme

The Edge/Chrome app window now opens with a title bar in the app's background colour
(a browser theme given to the window's own profile when it starts). Still open:

- Check it on Windows with Edge (tested with Chrome only so far).
- Switching theme inside the app changes the title bar the next time the window opens,
  not at once. `theme-color` can't do it: Edge/Chrome only use it for installed web apps.
- Full fix: show the app in its own native window (pywebview, bundled in the `.exe`) and
  draw the title bar inside the app (drag area, minimise / maximise / close), like
  Discord or Spotify, so it matches dark and light exactly and changes at once.

### [x] Shopify "one page" mode (the "First page only" toggle)

A third Shopify mode alongside full scan and "New products only": check only the
first page of the feed each time (fast, like New products only) but still alert on
**new products and restocks** (and new sizes) for the products on that page, instead
of new products only. Useful for drops where the new stock sits at the top of the
store. Asked for by Ross, 20 Dec 2026 (Unheardof drop).

## Ideas to consider

Suggestions that came up while building the app; delete any you don't want.

- [ ] Export / import tasks and proxy lists (back up or move to another PC).
- [ ] Task names: show the store's real name (e.g. "Unheardof", "Sneakersnstuff") with the
      domain underneath, instead of "Shopify · domain" over "All products". The icon and
      the filter buttons already show the store type.
- [ ] Status text is cut off in the task list ("Watching 198 products · 64 in …"): let it
      wrap onto a second line.
- [ ] Each store's own logo instead of the generic bag / star icons.
- [ ] Row buttons (stop, edit, duplicate, delete) only appear on hover, so the list looks
      calmer.
- [ ] Use the empty space under a short task list, e.g. a "Latest alerts" strip on the
      Tasks page.
